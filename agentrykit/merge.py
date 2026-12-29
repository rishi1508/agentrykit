"""`ak merge`: land a ticket (or a train of tickets) on main, locally, behind the gate.

Single ticket, run from its worktree (or `--ticket T-n`):
  1. pre-gate: `commands.pre_gate` with {files} = the files this ticket changed (fast, no lock)
  2. take a gate slot (`ak slot status` shows the queue; limits.gate_slots = 2 lets a second gate run when memory
     allows, built on top of what the first is testing: see 'a second gate on top of the first'). With merge.batch (default on), the
     holder also takes the other `ak merge` waiters of this project queued behind it (all of them by default;
     merge.batch_max > 0 caps the tickets in all) and gates them together as a train (bisect on red); each waiter then exits with its own
     ticket's result ("landed in a batch with T-n")
  3. rebase the ticket branch onto main
  4. run `commands.gate` in the worktree, with `commands.gate_timeout_min`, counted from when the gate command
     starts: waiting for the gate slot or for one of the machine's `[home] max_gates` slots is queue time
     (`--wait-max` limits the first). The worktree must hold
     exactly the commit: modified or untracked files (not ignored, or hidden by a name
     this branch added to a .gitignore) are refused first, because the
     gate would test them and they would not land
  5. fast-forward main to the tested commit (compare-and-swap; never a push). If main moved
     during the gate, rebase and gate again (merge.rebase_retries), unless the new commits touch only
     fast-lane paths or none of the ticket's (train's) files: then rebase and land on the green run.
     Otherwise only the tests of what landed run again on the rebased (train: merged) tree, commands.gate_slim
     on its paths, else the tests naming them (delta_command); a risky path, or nothing to narrow to, gates
     again in full (a train: refused, as before). Every gate run holds a machine gate slot, queued by
     the tickets' priority (P0 first); under load only 1 runs (slots.machine_gate_limit).
  PR mode (merge.mode = "pr"): steps 1-4 against the remote's main, then push the ticket branch
  and open (or update) a GitHub PR with gh; main is untouched. Needs approvals.push = false.
An `ak merge` that dies without a result (its chat retired and took the background merge with it, a kill) leaves
<state>/merges/<ticket>.json: the watcher notes it on the ticket and starts `ak merge --ticket` again.
A real conflict goes back to the worker: the conflicted files are listed in the output and on
the ticket, and a ticket already in review is requeued so a worker picks it up again.
Train (`--train T-1 T-2 ...`): merge the branches onto main in a scratch worktree, gate once;
if red, first re-run only the failed tests on the same merged tree (merge.flake_reruns): green = a flake, land and
file it on a board ticket; else bisect: split the train, land the halves that pass, isolate the culprits.

Owner-only (agentrykit/ownerstate.py): the gate records where it leaves main in the
owner's folder and refuses while main is anywhere else (a commit made on main by hand) until the owner runs
`ak merge --accept-main`, which any chat may run too (a forward move only,
logged with who, the commits and its --reason). A main that moved only by a sync from the shared remote is
accepted by itself (merge.auto_accept_remote; `ak merge --sync-remote` does the sync). Every move a chat accepts is
logged and listed for the owner. A ticket that changes .agentrykit/config.toml or .claude/settings*.json, or that is
in review waiting for the owner, lands from a chat only on the owner's signed approval of that branch tip (in 47 mode
also from the top chat, logged); the owner may also run ak merge themselves.

A gate may also be the project's own merge script, which rebases and fast-forwards main itself: when main
already sits on the commit the gate tested, that counts as merged.

Exit codes: 0 merged, 1 gate or pre-gate red, 2 conflict, 3 cannot start (dirty tree or
untracked files, no gate configured, main moved, bad ticket), 4 frozen (`ak freeze on`),
6 gate timed out (commands.gate_timeout_min; not a red gate: run ak merge again later, don't re-run the tests),
7 parked (`--park`: the gate was busy, so the ticket went to `parked` and the merge runs without the chat,
which retires and frees its slot for a queued ticket; the outcome reaches the ticket: green -> review with the
`--note` evidence, red, a conflict, a refusal or a timeout -> requeued so a fresh chat fixes it, frozen -> blocked).
5 is not used here (`ak do` uses it for "declined").
"""
from __future__ import annotations

import argparse
import contextlib
import contextvars
import datetime as _dt
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from agentrykit import gatescript, maincheck, nightly, ownerstate, slots, trust
from agentrykit._ccommon import (BRANCH_PREFIX, GitError, board_note, cfg_get, git, load_config,
                                 log_event, mem_available_gb, read_events, repo_root, state_dir, ticket_branch,
                                 toplevel)

OK, RED, CONFLICT, CANNOT, FROZEN, TIMEOUT, PARKED = 0, 1, 2, 3, 4, 6, 7


@dataclass
class Result:
    code: int
    message: str
    merged: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    gate_runs: int = 0
    head: str = ""
    pr_url: str = ""


def frozen_file(root: Path) -> Path:
    return state_dir(root) / "frozen"


ALLOW = "allow: "


def _frozen_lines(root: Path) -> list[str] | None:
    f = frozen_file(root)
    try:
        return f.read_text().splitlines()
    except FileNotFoundError:
        return None


def is_frozen(root: Path, branch: str = "") -> str | None:
    """The freeze reason, or None when merges are open. With `branch`: None also when the freeze's
    allow-list names that branch or its ticket (`ak freeze allow T-5`), e.g. the release's own fixes."""
    lines = _frozen_lines(root)
    if lines is None:
        return None
    if branch and branch_allowed(lines, branch):
        return None
    return next((x.strip() for x in lines if x.strip() and not x.startswith(ALLOW)), "") or "frozen"


def frozen_allow(root: Path) -> list[str]:
    return [x[len(ALLOW):].strip() for x in (_frozen_lines(root) or []) if x.startswith(ALLOW)]


def branch_allowed(lines: list[str], branch: str) -> bool:
    names = {x[len(ALLOW):].strip() for x in lines if x.startswith(ALLOW)}
    return bool(names & {branch, _ticket_of(branch)})


def freeze(root: Path, reason: str = "", allow: list[str] | tuple = ()) -> None:
    """Freeze merges (or change the reason), keeping the allow-list and adding `allow`."""
    keep = frozen_allow(root)
    names = keep + [a for a in allow if a and a not in keep]
    f = frozen_file(root)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text((reason or "frozen by the lead") + "\n" + "".join(f"{ALLOW}{a}\n" for a in names))


def set_allowed(root: Path, name: str, on: bool = True) -> list[str]:
    """Add or remove one branch or ticket on the allow-list of the current freeze. Returns the list."""
    lines = _frozen_lines(root)
    if lines is None:
        raise ValueError("merges are not frozen")
    reason = next((x for x in lines if x.strip() and not x.startswith(ALLOW)), "frozen by the lead")
    names = [a for a in frozen_allow(root) if a != name] + ([name] if on else [])
    frozen_file(root).write_text(reason + "\n" + "".join(f"{ALLOW}{a}\n" for a in names))
    log_event(root, "freeze_allow" if on else "freeze_disallow", name=name)
    return names


def pre_merge_hook(root: Path, cfg: dict, wt: Path, ticket: str, branch: str, logs: Path, stamp: str) -> None:
    """`commands.pre_merge`, just before the gate slot (a post to the team channel, say). Never blocks."""
    cmd = cfg_get(cfg, "commands.pre_merge", "") or ""
    if not cmd:
        return
    if not trust.allowed(root, cfg, "commands.pre_merge"):
        log_event(root, "pre_merge_failed", ticket=ticket, rc="untrusted")
        print(f"ak merge: skipped commands.pre_merge: {trust.refusal('commands.pre_merge')}", file=sys.stderr)
        return
    cmd = cmd.replace("{ticket}", shlex.quote(ticket)).replace("{branch}", shlex.quote(branch))
    rc, tail = run_cmd(cmd, wt, 2, logs / f"premerge-{ticket}-{stamp}.log")
    if rc:
        log_event(root, "pre_merge_failed", ticket=ticket, rc=rc)
        print(f"ak merge: commands.pre_merge failed ({rc}); merging anyway:\n{tail}", file=sys.stderr)


def _lower(nice: int):
    """preexec for a child: raise its nice value (the gate's `limits.gate_nice`)."""
    def f():
        with contextlib.suppress(OSError):
            os.nice(nice)
    return f


def _idle_io(pid: int) -> None:
    """Idle-class disk I/O for a just-started child, where `ionice` exists (Linux)."""
    if shutil.which("ionice"):
        subprocess.run(["ionice", "-c", "3", "-p", str(pid)], capture_output=True)


def run_cmd(cmd: str, cwd: Path, timeout_min: float, log: Path, *, nice: int = 0,
            tick=None, tick_sec: float = 20.0, env: dict | None = None) -> tuple[int, str]:
    """Run a shell command, tee to `log`, return (rc, last lines). `nice` > 0 runs it at that nice value
    with idle disk I/O; `tick()` is called every `tick_sec` while it runs (the gate renices other jobs)."""
    log.parent.mkdir(parents=True, exist_ok=True)
    limit = timeout_min * 60 if timeout_min else None
    apart = slots.own_share(cmd) if nice > 0 else None
    with log.open("w") as fh:
        p = subprocess.Popen(apart or cmd, shell=not apart, cwd=cwd, stdout=fh, stderr=subprocess.STDOUT,
                             start_new_session=True, preexec_fn=_lower(nice) if nice > 0 else None, env=env)
        if nice > 0:
            _idle_io(p.pid)
        t0 = time.monotonic()
        # The command runs in its own session, so a signal that stops us never reaches it: TERM/HUP
        # become SystemExit (INT is KeyboardInterrupt already) and the finally below stops its group.
        old = {}

        def _stop(signum, _frame):
            raise SystemExit(128 + signum)

        for s in (signal.SIGTERM, signal.SIGHUP):
            with contextlib.suppress(ValueError):  # not the main thread
                old[s] = signal.signal(s, _stop)
        try:
            while True:
                if tick:
                    with contextlib.suppress(Exception):
                        tick()
                step = tick_sec if tick else None
                if limit is not None:
                    left = limit - (time.monotonic() - t0)
                    if left <= 0:
                        raise subprocess.TimeoutExpired(cmd, limit)
                    step = min(step, left) if step else left
                try:
                    rc = p.wait(timeout=step)
                    break
                except subprocess.TimeoutExpired:
                    if limit is not None and time.monotonic() - t0 >= limit:
                        raise
        except subprocess.TimeoutExpired:
            fh.write(f"\n{STOP_MARK} {timeout_min} min: interrupting it so the test runner names what was "
                     "running and prints its summary\n")
            fh.flush()
            _interrupt_group(p)
            slots._kill_group(p)
            fh.flush()
            names = running_tests(log.read_text(errors="replace"))
            if names:
                fh.write(f"\n{RUNNING_MARK} {', '.join(names)}\n")
            fh.write(f"\n[ak] timed out after {timeout_min} min\n")
            rc = 124
        finally:
            for s, h in old.items():
                signal.signal(s, h)
            # stopped, failed or done: leave nothing of its group running (our own child's group only)
            slots._kill_group(p, grace=0 if p.poll() is not None else 5.0)
    tail = "\n".join(log.read_text(errors="replace").splitlines()[-15:])
    return rc, tail


TIMED_OUT = 124
STOP_MARK = "[ak] gate timeout reached after"
RUNNING_MARK = "[ak] running at the stop:"
INTERRUPT_GRACE = 30.0   # seconds the test runner gets after SIGINT to print what it ran, before the group is killed

_CRASHED = re.compile(r"crashed while running '([^']+)'")                 # pytest-xdist, a worker interrupted
_KBI_AT = re.compile(r"^(\S+?\.py:\d+): KeyboardInterrupt\s*$", re.M)      # pytest, where the interrupt hit
_V_START = re.compile(r"^(\S+\.py::\S+?)\s*$", re.M)                       # -v: a test id printed as it starts
_TEST_ID = re.compile(r"\S+\.py::\S+")
_OUTCOME = re.compile(r"\b(?:PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b")


def _group_pids(pgid: int) -> dict[int, int]:
    """pid -> parent pid of every live process in the process group `pgid` (empty when ps fails)."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "pgid="], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    pids = {}
    for line in out.splitlines():
        f = line.split()
        if len(f) == 3 and f[2] == str(pgid):
            pids[int(f[0])] = int(f[1])
    return pids


def _interrupt_group(p: subprocess.Popen, grace: float | None = None) -> None:
    """SIGINT before the kill, so a test runner says what it was running and prints its summary: first the
    group's leaves (pytest itself, or its xdist workers, whose controller then names the test each one ran), then
    the whole group if it still runs at half time; `grace` seconds (INTERRUPT_GRACE) in all. The caller kills what is left."""
    grace = INTERRUPT_GRACE if grace is None else grace
    pgid = p.pid
    if pgid == os.getpgid(0):
        return
    t0 = time.monotonic()
    members = _group_pids(pgid)
    for pid in [x for x in members if x not in members.values()]:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGINT)
    if members:
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.wait(timeout=grace / 2)   # 3 s cut the report short on a busy machine
    if p.poll() is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGINT)
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.wait(timeout=max(0.0, grace - (time.monotonic() - t0)))


def running_tests(text: str) -> list[str]:
    """The tests a stopped gate's log shows as running at the stop (at most 10): pytest-xdist's "crashed while
    running" ids and pytest's KeyboardInterrupt location after the stop, and with -v the ids that started but have
    no outcome. Empty = the log names none."""
    before, _, after = text.partition(STOP_MARK)
    names = _CRASHED.findall(after)
    names += [x for x in _KBI_AT.findall(after) if "site-packages" not in x and "/lib/python" not in x]
    done = {x for line in before.splitlines() if _OUTCOME.search(line) for x in _TEST_ID.findall(line)}
    names += [x for x in _V_START.findall(before) if x not in done]
    return list(dict.fromkeys(names))[:10]


_TIMEOUT_LINES = ("[ak] timed out after", "[ak] the gate did not stop at its timeout")


def timed_out(rc: int, tail: str) -> bool:
    """The command was stopped at its timeout by ak (run_cmd, or the strict tier's gate side), not failed."""
    return rc == TIMED_OUT and any(x in tail for x in _TIMEOUT_LINES)


def timeout_message(timeout_min: float, log: Path) -> str:
    """What a gate timeout says: not a red gate, and what to do (a timeout read as red is re-run
    at once, adding load)."""
    try:
        text = log.read_text(errors="replace")
    except OSError:
        text = ""
    before = text.partition(STOP_MARK)[0]     # what the runner says after the interrupt is not a failure
    seen = ("the log shows a test failure before the stop" if re.search(r"\bFAILED\b|\b[1-9]\d* failed\b", before)
            else "no test failure seen")
    ran = re.search(re.escape(RUNNING_MARK) + r" (.+)", text)
    seen += f"; running at the stop: {ran.group(1).strip()}" if ran else "; the log names no running test"
    load, cores = os.getloadavg()[0], os.cpu_count() or 1
    busy = "the machine was busy" if load >= cores * 0.75 else "the machine was not busy, so the gate may hang"
    return (f"gate timed out after {timeout_min:g} min ({seen}); {busy} (load {load:.1f} on {cores} cores). "
            f"Not a failed gate: run ak merge again later, don't re-run the tests. Log {log}")


_UNSET = object()


def gate_workers(cfg: dict, *, cores: int | None = None, mem_gb: float | None | object = _UNSET) -> int:
    """Test workers for a gate: half the cores, at most `limits.gate_workers`, and no more than the free
    memory holds at `limits.gate_worker_gb` each; at least 1. Memory unknown: at most 2, the old fixed count."""
    cores = cores or os.cpu_count() or 1
    mem = mem_available_gb() if mem_gb is _UNSET else mem_gb
    n = min(int(cfg_get(cfg, "limits.gate_workers", 4) or 1), cores // 2)
    if mem is None:
        n = min(n, 2)
    else:
        n = min(n, int(mem // float(cfg_get(cfg, "limits.gate_worker_gb", 2.0) or 2.0)))
    return max(1, n)


_GATE_TICKETS: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar("ak_gate_tickets", default=())


@contextlib.contextmanager
def gating(tickets):
    """The gate runs inside queue for the machine slot as `tickets` (gate_priority)."""
    tok = _GATE_TICKETS.set(tuple(tickets))
    try:
        yield
    finally:
        _GATE_TICKETS.reset(tok)


def gate_priority(root: Path, tickets) -> int:
    """The machine gate queue's priority for `tickets`: the highest of their board priorities, as
    slots.priority_rank (P0 = 2); a ticket the board does not have counts as P1."""
    ranks = []
    try:
        from agentrykit.board import board_for
        b = board_for(root)
    except Exception:  # noqa: BLE001 - no readable board: P1
        b = None
    for t in tickets:
        try:
            ranks.append(slots.priority_rank(b.get(t).get("priority")) if b else 1)
        except Exception:  # noqa: BLE001 - not on the board
            ranks.append(1)
    return max(ranks, default=1)


class TreeMoved(Exception):
    """The ticket's worktree changed while its gate waited or ran: what was tested is not what would land."""


def _moved_waiting(wt: Path, head: str) -> str:
    """Why the gate must not start on this worktree any more ("" = it is still the noted commit)."""
    now = git("rev-parse", "HEAD", cwd=wt)
    if now != head:
        return f"the branch moved while its gate waited ({head[:9]} -> {now[:9]})"
    files = git("diff", "--name-only", "HEAD", cwd=wt).split("\n")
    return f"files were edited while the gate waited: {', '.join(files[:5])}" if files != [""] else ""


READY_SEC = 15.0            # commands.gate_ready is asked this often while a gate waits
READY_TIMEOUT = 20.0
GAVE_BACK = 75              # EX_TEMPFAIL: a gate with commands.gate_ready can't start after all
GAVE_BACK_SEC = 120.0       # ... and is not asked again for this long, so it doesn't take turn after turn


def _ready_answer(root: Path, cmd: str) -> str:
    """Why `commands.gate_ready` says the gate can't start now ("" = it can)."""
    p = subprocess.Popen(cmd, shell=True, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, errors="replace", start_new_session=True)
    try:
        out = p.communicate(timeout=READY_TIMEOUT)[0]
    except subprocess.TimeoutExpired:
        return f"commands.gate_ready: no answer in {READY_TIMEOUT:g} s"
    finally:
        if p.poll() is None:
            slots._kill_group(p, grace=0)
    lines = out.strip().splitlines()
    return (lines[-1][:200] if lines else f"commands.gate_ready: exit {p.returncode}") if p.returncode else ""


def _gate_ready(root: Path, cfg: dict):
    """`ready(gave_back=False)` for machine_gate from `commands.gate_ready`, None when it is not set or not approved.
    The answer is kept for READY_SEC; `gave_back=True` closes it for GAVE_BACK_SEC."""
    cmd = cfg_get(cfg, "commands.gate_ready", "") or ""
    if not cmd:
        return None
    if not trust.allowed(root, cfg, "commands.gate_ready"):
        print("ak merge: commands.gate_ready is not approved (ak trust); the gate waits without it", file=sys.stderr)
        return None
    until, why = 0.0, ""

    def ready(gave_back: bool = False) -> str:
        nonlocal until, why
        if gave_back:
            until, why = time.monotonic() + GAVE_BACK_SEC, "gave its turn back: the gate could not start"
        elif time.monotonic() >= until:
            why = _ready_answer(root, cmd)
            until = time.monotonic() + READY_SEC
        return why
    return ready


def gate_run(cfg: dict, root: Path, cmd: str, cwd: Path, timeout_min: float, log: Path,
             base: str = "", head: str = "") -> tuple[int, str]:
    """The gate itself: in one of the machine's `[home] max_gates` slots (waiting for it is queue time: the timeout
    starts with the command), at `limits.gate_nice`, pushing other slot jobs to `limits.nice_during_gate` and
    workers' own builds and tests to `limits.test_nice`. The command gets AK_GATE=1, so a slot it asks
    for goes ahead of other waiters of that kind, and AK_GATE_WORKERS, the test workers it may use,
    counted when it starts: workers' builds are at test_nice by then. With `base`, AK_GATE_BASE = the commit the tree
    was built on, so a script picking tests from `git diff "$AK_GATE_BASE"...HEAD` sees only the tickets it
    gates, not those of a gate it is stacked on. The machine slot is queued by the gated tickets' priority (the
    tickets _GATE_TICKETS names). `commands.gate_own_turn`: no machine slot, commands.gate takes it.
    `commands.gate_ready`: asked before the slot is taken; a gate that exits GAVE_BACK then waits again.
    `head`: the commit that would land; TreeMoved when `cwd` is something else once the turn came."""
    name = cfg_get(cfg, "project.name", "") or root.name
    tickets = _GATE_TICKETS.get()

    def tick():
        slots.nice_others(root, cfg)
        slots.nice_workers(root, cfg)
    whole = cmd == cfg_get(cfg, "commands.gate", "")
    small = {} if whole else slots.short_lane(root, cfg, f"{name}: slim gate", narrow=True)
    own = whole and cfg_get(cfg, "commands.gate_own_turn", False)
    ready = None if own else _gate_ready(root, cfg)
    wait = {}
    if ready:
        wait = {"ready": ready, "since": time.time()}       # `since`: its place in the queue, also after it gave the slot back
        if closed := small.get("short"):
            small["short"] = lambda: ready() or closed()
    while True:
        turn = contextlib.nullcontext() if own else slots.machine_gate(
            f"{name}: {log.stem}", on_wait=_say_machine_wait, project=name, tickets=tickets, priority=gate_priority(root, tickets),
            **small, **wait)
        with turn as lane, gatescript.prepared(root, cfg, cmd, cwd) as c:
            if head and (why := _moved_waiting(cwd, head)):
                raise TreeMoved(why)
            rc, tail = run_cmd(c, cwd, timeout_min, log, nice=int(cfg_get(cfg, "limits.gate_nice", 10) or 0), tick=tick,
                               env={**os.environ, **slots.turn_env(), "AK_GATE": "1", "AK_GATE_WORKERS": str(gate_workers(cfg)),
                                    **(slots.short_env() if slots.is_short(lane) else {}),
                                    **({"AK_GATE_BASE": base} if base else {})})
            small.get("done", {})["rc"] = rc
        if not ready or rc != GAVE_BACK:
            return rc, tail
        ready(gave_back=True)
        print("ak merge: the gate could not start and gave the machine's slot back (exit 75); it keeps its place and "
              f"waits again. Log: {log}", file=sys.stderr)


def _say_machine_wait(n: int) -> None:
    _, why = slots.machine_gate_limit()
    cap = why or f"[home] max_gates = {n}"
    print(f"ak merge: {n} gate(s) already run on this machine, or wait ahead of this one ({cap}); waiting for its "
          "turn, P0 first (queue time: commands.gate_timeout_min starts with the gate itself)", file=sys.stderr)


def wait_gate_idle(root: Path, cfg: dict, ticket: str, *, poll: float = 15.0) -> bool:
    """Before a pre-gate: wait while a gate is testing, at most `commands.pre_gate_wait_gate_min`.
    True when no gate runs now; False when it gave up and the pre-gate runs anyway."""
    limit = float(cfg_get(cfg, "commands.pre_gate_wait_gate_min", 0) or 0) * 60
    if not limit:
        return True
    t0, told = time.monotonic(), False
    while slots.holders(root, "gate"):
        if time.monotonic() - t0 >= limit:
            log_event(root, "pre_gate_wait_gave_up", ticket=ticket, waited_sec=round(limit))
            return False
        if not told:
            print("ak merge: a gate is testing; the pre-gate waits for it "
                  f"(at most {limit / 60:.0f} min, commands.pre_gate_wait_gate_min)", file=sys.stderr)
            told = True
        time.sleep(poll)
    return True


def pre_gate_run(root: Path, cfg: dict, ticket: str, cmd: str, cwd: Path, log: Path) -> tuple[int, str]:
    wait_gate_idle(root, cfg, ticket)
    with gatescript.prepared(root, cfg, cmd, cwd) as cmd:
        return run_cmd(cmd, cwd, float(cfg_get(cfg, "commands.pre_gate_timeout_min", 10)), log,
                       nice=int(cfg_get(cfg, "limits.test_nice", 15) or 0))


def changed_files(cwd: Path, main: str) -> list[str]:
    out = git("diff", "--name-only", "--diff-filter=ACMR", "--end-of-options", f"{main}...HEAD", cwd=cwd)  # main_branch is never an option
    return [f for f in out.splitlines() if f]


def _main_worktree(root: Path, main: str) -> Path | None:
    from agentrykit.worktree import list_worktrees
    for w in list_worktrees(root):
        if w.get("branch") == main:
            return Path(w["path"])
    return None


def _dirty_overlap(wt: Path, old: str, new: str) -> list[str]:
    """The files old..new changes that checkout `wt` has uncommitted (staged, unstaged or untracked) changes
    to: git's fast-forward would refuse on them. Ignored files are not listed: git overwrites those."""
    changed = set(git("diff", "-z", "--name-only", "--no-renames", old, new, cwd=wt, raw=True).split("\0"))
    status = git("status", "-z", "--porcelain", "--no-renames", "--untracked-files=all", cwd=wt, raw=True)
    return sorted({e[3:] for e in status.split("\0") if e} & changed - {""})


def dirty_main_problem(root: Path, main: str, old: str, new: str, wt: Path | None = None) -> str | None:
    """Why landing old..new would stop on the main checkout's uncommitted changes (one line, every
    file; a main_checkout_dirty event), or None. Before the gate (old = the merge base) it saves a wasted gate run."""
    wt = wt or _main_worktree(root, main)
    dirty = _dirty_overlap(wt, old, new) if wt else []
    if not dirty:
        return None
    log_event(root, "main_checkout_dirty", path=str(wt), files=dirty, new=new)
    return (f"{main} not moved: main checkout {wt} has uncommitted changes in: {', '.join(dirty)}; "
            "commit or stash them, then ak merge again")


def _dirty_before_gate(root: Path, main: str, tips: list[str]) -> str | None:
    """The landing check, run on what each ticket changes since it left main, before the gate slot."""
    for tip in tips:
        why = dirty_main_problem(root, main, git("merge-base", main, tip, cwd=root), tip)
        if why:
            return why
    return None


def advance_main(root: Path, main: str, new: str, expected_old: str) -> None:
    """Move `main` from expected_old to new, fast-forward only. Where main is checked out,
    its working tree follows (git merge --ff-only), so nobody's checkout goes stale."""
    cur = git("rev-parse", main, cwd=root)
    if cur == new and cur != expected_old and subprocess.run(
            ["git", "merge-base", "--is-ancestor", expected_old, new], cwd=root).returncode == 0:
        return  # the gate itself landed this commit (a project's own merge script)
    if cur != expected_old:
        raise GitError(f"{main} moved during the gate ({expected_old[:9]} -> {cur[:9]}); run ak merge again")
    if subprocess.run(["git", "merge-base", "--is-ancestor", cur, new], cwd=root).returncode != 0:
        raise GitError(f"{new[:9]} is not a fast-forward of {main}")
    wt = _main_worktree(root, main)
    if wt:
        # never over the owner's uncommitted work (never stashed or reset either): refuse before git does,
        # on one line naming the checkout and every file, so the result event and the board note keep them all
        why = dirty_main_problem(root, main, cur, new, wt)
        if why:
            raise GitError(why)
        try:
            git("merge", "--ff-only", "--quiet", new, cwd=wt)
        except GitError as e:   # refused anyway (a change made after the check): git's lines, on one
            raise GitError(f"{main} not moved: git refused the fast-forward in main checkout {wt}: "
                           + " ".join(str(e).split())) from None
    else:
        git("update-ref", f"refs/heads/{main}", new, expected_old, cwd=root)


@contextlib.contextmanager
def land_lock(root: Path):
    """Held while main moves, and for a whole fast-lane merge (rebase + land): seconds, never a gate run."""
    d = state_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "land.lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


FAST_LANE_DEFAULT = ["docs/**", "*.md"]


def fast_lane(root: Path, files: list[str]) -> bool:
    """Every file matches merge.fast_lane_paths and none is protected or a gate input, both read from main's
    config (a branch cannot widen the lane): such a change lands without the gate."""
    cfg = _main_cfg(root)
    pats = cfg_get(cfg, "merge.fast_lane_paths", FAST_LANE_DEFAULT) or []
    return (bool(files) and all(any(ownerstate.matches(f, p) for p in pats) for f in files)
            and not ownerstate.protected_paths(files, cfg))


FULL_GATE_DEFAULT = ["**/migrations/**", "**/schema*", "**/auth/**", "**/permissions/**", "**/terraform/**",
                     "**/infra/**", "**/*.tf"]


def gate_tier(root: Path, cfg: dict, files: list[str], kept: list[str]) -> tuple[str, str]:
    """(tier, why) for a gated merge changing `files` (a batch or train: all its tickets' files; `kept` = those
    still there, for {files}). slim = commands.gate_slim, when it is set and approved and no file matches
    merge.full_gate_paths, is protected or is a gate input (read from main's config); else full = commands.gate.
    why is "" when gate_slim is not set (tiers off)."""
    slim = cfg_get(cfg, "commands.gate_slim", "") or ""
    if not slim:
        return "full", "set commands.gate_slim: merges run the changed piece's tests" if nightly.hours() else ""
    if not trust.allowed(root, cfg, "commands.gate_slim"):
        return "full", "commands.gate_slim is not approved (ak trust)"
    risky = risky_paths(root, files)
    if risky and nightly.hours():       # the area's own tests, not the whole suite
        # a changed test runs by itself; one that is protected, or was deleted, does not count as covered
        own = {f for f in kept if is_test_file(f)} - set(ownerstate.protected_paths(risky, _main_cfg(root)))
        bare = [f for f in risky if f not in own and not area_tests(_main_cfg(root), root, [f])]
        if not bare and "{files}" in slim:
            return "slim", f"{len(files)} changed file(s), with the tests of the risky area ({risky[0]})"
        risky = bare or risky
    if risky:
        return "full", f"{risky[0]} is a risky path" + (f" (+{len(risky) - 1} more)" if len(risky) > 1 else "") \
            + (", merge.area_tests names no tests for it" if nightly.hours() else "")
    if "{files}" in slim and not kept:
        return "full", "no changed file left to name in {files}"
    code = lambda fs: [f for f in fs if not is_test_file(f) and not f.endswith((".md", ".txt"))]  # noqa: E731
    gone = code(set(files) - set(kept))
    if "{files}" in slim and len(gone) > len(code(kept)):       # 64 deleted, 2 changed: the slim gate found no test
        return "full", f"it deletes {len(gone)} code file(s), and {{files}} names only what is left"
    return "slim", f"{len(files)} changed file(s), none on merge.full_gate_paths or protected"


def area_tests(cfg: dict, cwd: Path, files: list[str]) -> list[str]:
    """merge.area_tests: the tracked test files in `cwd` of the areas `files` are in."""
    pats: list[str] = []
    for entry in cfg_get(cfg, "merge.area_tests", []) or []:
        area, _, tests = str(entry).partition("=>")
        if any(ownerstate.matches(f, area.strip()) for f in files):
            pats += [t.strip() for t in tests.split(",") if t.strip()]
    if not pats:
        return []
    r = subprocess.run(["git", "ls-files", "-z"], cwd=cwd, capture_output=True)
    return sorted(f for f in r.stdout.decode(errors="replace").split("\0")
                  if f and any(ownerstate.matches(f, p) for p in pats))


def risky_paths(root: Path, files: list[str]) -> list[str]:
    """The `files` on merge.full_gate_paths, else the protected ones (both read from main's config)."""
    mcfg = _main_cfg(root)
    pats = cfg_get(mcfg, "merge.full_gate_paths", FULL_GATE_DEFAULT) or []
    return [f for f in files if any(ownerstate.matches(f, p) for p in pats)] or ownerstate.protected_paths(files, mcfg)


def delta_command(root: Path, cfg: dict, cwd: Path, old: str, new: str) -> tuple[str, str]:
    """(command, why) for re-checking a green gate run on `old` after main moved to `new` by commits touching the
    gated ticket's (train's) files: run only the tests of what landed, not the whole gate again. {files} =
    the paths old..new changed that are still in `cwd` (the rebased tree): commands.gate_slim with them (and the
    tests naming them), when it is set and approved; else the test files among them and the tests naming them
    (merge.slim_test_dirs), through commands.gate_rerun / targeted_test. ("", why) = gate again in full: old is
    not under new, a path is risky (merge.full_gate_paths, protected, a gate input), or there is nothing to run."""
    if not old or old == new or not _is_ancestor(root, old, new):
        return "", "main was not moved forward"
    paths = range_info(root, old, new)["paths"]
    risky = risky_paths(root, paths)
    if risky:
        return "", f"{risky[0]} is a risky path"
    kept = sorted(f for f in paths if (Path(cwd) / f).exists())
    if not kept:
        return "", "no changed file is left to test"
    why = f"main moved by {len(paths)} path(s) the gated change also touches: re-running only their tests"
    slim = cfg_get(cfg, "commands.gate_slim", "") or ""
    if "{files}" in slim and trust.allowed(root, cfg, "commands.gate_slim"):
        return tier_command(cfg, "slim", kept, cwd), why
    tests = [f for f in kept if is_test_file(f)] + naming_tests(cfg, cwd, kept)
    cmd = rerun_command(cfg, list(dict.fromkeys(tests))) if tests and rerun_allowed(root, cfg) else ""
    return (cmd, why) if cmd else ("", "no test names the paths that landed (set commands.gate_slim or "
                                       "merge.slim_test_dirs)")


def _imports(path: str) -> re.Pattern | None:
    """For a changed .py path, a pattern matching a direct import of its module: `import a.b`,
    `from a.b import x`, `from a import (..., b)`; the dotted name drops a leading src/ and a trailing __init__."""
    if not path.endswith(".py"):
        return None
    parts = path[:-3].split("/")
    parts = parts[1:] if parts[0] == "src" and len(parts) > 1 else parts
    parts = parts[:-1] if parts[-1] == "__init__" and len(parts) > 1 else parts
    if not all(p.isidentifier() for p in parts):
        return None
    mod = r"\.".join(parts)
    alts = [rf"(?:from|import)[ \t]+{mod}(?![\w.])", rf"from[ \t]+{mod}\.", rf"import[ \t]+{mod}\."]
    if len(parts) > 1:
        pkg = r"\.".join(parts[:-1])
        alts.append(rf"from[ \t]+{pkg}[ \t]+import[ \t]+(?:\([^)]*|[^\n]*)\b{parts[-1]}\b(?!\.)")
    return re.compile(rf"^[ \t]*(?:{'|'.join(alts)})", re.M)


def naming_tests(cfg: dict, cwd: Path, kept: list[str], dirs: list[str] | None = None) -> list[str]:
    """Tracked files under merge.slim_test_dirs (or `dirs`; in `cwd`) that name a `kept` path as a string or
    import its Python module, not in `kept`; a path named by more than merge.slim_test_cap files adds
    none. [] dirs (the default) = off."""
    dirs = dirs or cfg_get(cfg, "merge.slim_test_dirs", []) or []
    if not dirs or not kept:
        return []
    cap = int(cfg_get(cfg, "merge.slim_test_cap", 30))
    r = subprocess.run(["git", "ls-files", "-z", "--", *dirs], cwd=cwd, capture_output=True)
    texts = {}
    for f in (r.stdout.decode(errors="replace").split("\0") if r.returncode == 0 else []):
        if f and f not in kept:
            try:
                texts[f] = (Path(cwd) / f).read_text(errors="replace")
            except OSError:
                pass
    out = set()
    for path in kept:
        imp = _imports(path)
        hits = [f for f, text in texts.items() if path in text or (imp and imp.search(text))]
        if len(hits) <= cap:
            out.update(hits)
    return sorted(out)


def tier_command(cfg: dict, tier: str, kept: list[str], cwd: Path | None = None) -> str:
    """The gate command of `tier`; {files} = `kept` (none: the full gate), plus, with `cwd`, the test files
    naming one of them (naming_tests)."""
    gate = cfg_get(cfg, "commands.gate", "") or ""
    slim = cfg_get(cfg, "commands.gate_slim", "") or ""
    if tier != "slim" or ("{files}" in slim and not kept):
        return gate
    if "{files}" in slim and cwd is not None:
        extra = naming_tests(cfg, cwd, kept) + (area_tests(cfg, cwd, kept) if nightly.hours() else [])
        kept = list(dict.fromkeys([*kept, *extra]))
    return slim.replace("{files}", " ".join(shlex.quote(f) for f in kept))


_FAILED_LINE = re.compile(r"^\s*(?:FAILED|ERROR|FAIL)\s+(\S+)")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def failed_test_names(text: str) -> list[str]:
    """For gate_bisect: the test ids a red gate log names as failed, in order, once each: pytest's `FAILED path::id` / `ERROR path`
    summary lines (-rf), vitest's and jest's `FAIL path`. Only a token that looks like a file (or a pytest id)
    counts, so `FAILED (errors=1)` is not one. [] = the log names no failed test."""
    out: list[str] = []
    for line in _ANSI.sub("", text).splitlines():
        m = _FAILED_LINE.match(line)
        if m:
            tid = m.group(1)
            if re.fullmatch(r"[\w./@+-]+\.\w+", tid.split("::", 1)[0]) and tid not in out:
                out.append(tid)
    return out


def is_test_file(path: str) -> bool:
    """A test file by its name: test_*, *_test.*, *.test.*, *.spec.*, or under a __tests__ folder."""
    name = path.rsplit("/", 1)[-1]
    return (name.startswith("test_") or bool(re.search(r"_test\.\w+$|\.(test|spec)\.\w+$", name))
            or "__tests__/" in path)


def bisect_files(failed: list[str], own: list[str], cwd: Path, others: set[str]) -> list[str]:
    """{files} for a bisect half: the tests that failed in the red run above it, then the test files its own
    tickets changed. A failed test whose file another ticket of that run added (not in this half's checkout) is
    left out; a failed id inside one of its own test files is named by that file."""
    own_tests = [f for f in own if is_test_file(f)]
    keep = []
    for tid in failed:
        f = tid.split("::", 1)[0]
        if f in own_tests or (f in others and not (Path(cwd) / f).exists()):
            continue
        keep.append(tid)
    return keep + own_tests


def kept_names(root: Path, main: str, tip: str) -> list[str]:
    """The paths the branch adds or changes against main (no deletions): what {files} names."""
    out = git("diff", "--name-only", "--diff-filter=ACMR", f"{main}...{tip}", cwd=root)
    return [f for f in out.splitlines() if f]


def fast_lane_moved(root: Path, old: str, new: str, mine: list[str] = ()) -> bool:
    """main went old -> new only by fast-lane files, or only by files that `mine` (the paths the gated
    ticket or train changes) does not touch: a gate run on old still holds for new."""
    if old == new or not _is_ancestor(root, old, new):
        return False
    paths = range_info(root, old, new)["paths"]
    return fast_lane(root, paths) or bool(mine) and not set(paths) & set(mine)


def diff_paths(root: Path, a: str, b: str) -> list[str]:
    """Every path that differs between a and b."""
    return [f for f in git("diff", "--name-only", "--no-renames", a, b, cwd=root).splitlines() if f]


def _human() -> bool:
    """A person runs this ak merge, not a chat (agentrykit/owner.py also looks at the processes above)."""
    from agentrykit import owner
    return not owner.in_chat()


def main_problem(root: Path) -> str | None:
    """None when the trunk (ownerstate.trunk) is where the gate left it (the first merge on this machine records
    it), or when it moved only by a sync from the shared remote that passes every check of remote_sync_problem
    (merge.auto_accept_remote): then the new main is recorded and the move is logged
    (main_synced) for the owner. A record taken from another branch is a trunk change, never a sha compare."""
    main = ownerstate.trunk(root)
    cur = git("rev-parse", main, cwd=root)
    rec, was = ownerstate.recorded_main(root), ownerstate.recorded_branch(root)
    if was and was != main:
        return (f"the trunk changed from {was} to {main} (project.main_branch): the gate's record is for {was}. "
                f"Check `git log {main}`, then `ak merge --accept-main --reason \"<why>\"`; "
                "no merge lands until then")
    if rec is None:
        ownerstate.record_main(root, cur)
        return None
    if rec == cur:
        return None
    cfg = _main_cfg(root)
    why = None
    if cfg_get(cfg, "merge.auto_accept_remote", True):
        why = remote_sync_problem(root, cfg, main, rec, cur)
        if why is None:
            ownerstate.record_main(root, cur)
            _seen(root, cfg, "main_synced", range_info(root, rec, cur), by="remote sync")
            return None
    return (f"{main} moved outside the gate ({rec[:9]} -> {cur[:9]}): commits on {main} that no gate tested"
            + (f" (not a plain sync from the remote: {why})" if why else "") + ". "
            f"Check them (`git log {rec[:9]}..{main}`), then `ak merge --accept-main --reason \"<why>\"`; "
            "no merge lands until then")


# ---------------------------------------------------------------- main moved: remote sync and 47 mode (section 9)

def _main_cfg(root: Path) -> dict:
    """Main's own config (never a branch's: a branch cannot loosen what main accepts)."""
    try:
        return load_config(root)
    except Exception:  # noqa: BLE001 - no readable config: the defaults, and the fixed protected list still holds
        return {}


def _is_ancestor(root: Path, a: str, b: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", a, b], cwd=root,
                          capture_output=True).returncode == 0


def move_problem(root: Path, rec: str, new: str) -> str | None:
    """None when rec -> new is a forward move (rec is an ancestor of new): the only move main may be accepted to.
    Else why: a backwards move (new is an ancestor of rec: a reset dropped gated commits) or an unrelated one."""
    if _is_ancestor(root, rec, new):
        return None
    if _is_ancestor(root, new, rec):
        return f"{new[:9]} is behind the recorded {rec[:9]} (a backwards move drops `git log {new[:9]}..{rec[:9]}`)"
    return f"{new[:9]} does not descend from the recorded {rec[:9]} (history was rewritten)"


def patch_id(root: Path, sha: str) -> str:
    """`git patch-id --stable` of one commit: the same change keeps it across a rebase. "" for a merge commit
    (diff-tree shows no patch for one) or an empty commit."""
    d = subprocess.run(["git", "diff-tree", "-p", "--root", "--no-color", sha], cwd=root, capture_output=True)
    if d.returncode or not d.stdout.strip():
        return ""
    r = subprocess.run(["git", "patch-id", "--stable"], input=d.stdout, cwd=root, capture_output=True)
    words = r.stdout.decode(errors="replace").split()
    return words[0] if words else ""


def record_gated(root: Path, old: str, new: str) -> None:
    """The gate landed old..new: remember each commit's patch-id (remote_sync_problem's condition 3)."""
    try:
        shas = git("rev-list", f"{old}..{new}", cwd=root).split() if old else [new]
        ownerstate.record_gated(root, [patch_id(root, x) for x in shas])
    except Exception:  # noqa: BLE001 - the merge landed; a missing record only makes a later sync ask the owner
        pass


def range_info(root: Path, old: str, new: str) -> dict:
    """old..new for the logs: count, commits (sha, author email), sorted authors and every path that differs."""
    rows = [ln.split(" ", 1) for ln in git("log", "--format=%H %ae", f"{old}..{new}", cwd=root).splitlines() if ln]
    commits = [(r[0], r[1] if len(r) > 1 else "") for r in rows]
    paths = [f for f in git("diff", "--name-only", "--no-renames", old, new, cwd=root).splitlines() if f]
    return {"old": old, "new": new, "count": len(commits), "commits": commits,
            "authors": sorted({e for _, e in commits if e}), "paths": paths}


def remote_sync_problem(root: Path, cfg: dict, main: str, rec: str, cur: str) -> str | None:
    """Why rec..cur is NOT a plain sync from the shared remote (None = it is, accept it). All four must hold:
    1. a pure fast-forward of the recorded main (a rewrite stays the owner's);
    2. every new commit is already on <merge.remote>/<main> as last fetched;
    3. no new commit by this project's local git user unless the gate landed its patch-id (a chat cannot push
       untested work and sync it back);
    4. no protected path (ownerstate.protected_paths, the list owner_problem uses)."""
    remote = str(cfg_get(cfg, "merge.remote", "origin") or "origin")
    if why := move_problem(root, rec, cur):
        return why
    up = git("rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{main}^{{commit}}", cwd=root, check=False)
    if not up:
        return f"no {remote}/{main} fetched to compare with"
    if not _is_ancestor(root, cur, up):
        return f"{main} has commits that are not on {remote}/{main} (`git log {remote}/{main}..{main}`)"
    info = range_info(root, rec, cur)
    me = git("config", "user.email", cwd=root, check=False).strip().lower()
    if not me:
        return "no local git user.email to tell this machine's commits from the remote's"
    done = ownerstate.gated(root)
    mine = [sha[:9] for sha, email in info["commits"]
            if email.lower() == me and patch_id(root, sha) not in done]
    if mine:
        return f"commit(s) by the local git user {me} that no gate tested: {' '.join(mine)}"
    prot = ownerstate.protected_paths(info["paths"], cfg or None)
    if prot:
        return f"it changes {', '.join(prot)}, which only the owner accepts"
    return None


def _seen(root: Path, cfg: dict, kind: str, info: dict, *, by: str, post: bool = False, reason: str = "") -> None:
    """A main move accepted without the owner: the event log, the task pane's "Accepted for you" list, and
    (post) one line on the channel for the owner."""
    ev = {k: info[k] for k in ("old", "new", "count", "authors")}
    ev["paths"] = info["paths"][:50]
    if reason:
        ev["reason"] = reason
        ev["commits"] = [c for c, _ in info.get("commits", [])][:200]
    log_event(root, kind, by=by, **ev)
    from agentrykit.board import now as _now
    ownerstate.add_accepted(root, {"kind": kind, "at": _now(), "by": by, **ev})
    if not post:
        return
    body = (f"**main accepted by {by}**: {info['old'][:9]}..{info['new'][:9]}, {info['count']} commit(s) by "
            f"{', '.join(info['authors']) or 'nobody'}; check `git log {info['old'][:9]}..{info['new'][:9]}`"
            + (f"; reason: {reason}" if reason else ""))
    try:
        from agentrykit import channel as CH
        from agentrykit import roles as R
        if CH.enabled(cfg):
            CH.post(root, body, sender="ak merge", to=[R.top_role(cfg)])
    except Exception:  # noqa: BLE001 - the event and the pane still show it
        pass


def accept_main(root: Path, cfg: dict | None = None, reason: str = "") -> str:
    """Accept main as it is now (after a commit outside the gate). Any chat may: its accept is logged with
    who, old..new, the commits and `reason`, posted and listed for the owner. A backwards or unrelated move is
    refused for everyone (move_problem). The owner's own accept at a terminal also marks that list seen."""
    from agentrykit import owner
    why = owner.refusal("ak merge --accept-main", root=root)     # strict mode only
    if why:
        raise GitError(why)
    cfg = cfg if cfg is not None else load_config(root)
    main = ownerstate.trunk(root)
    cur = git("rev-parse", main, cwd=root)
    old, branch = ownerstate.recorded_main(root), ownerstate.recorded_branch(root)
    switched = bool(branch and branch != main)  # a new trunk: its sha is never compared with the old branch's
    if old and old != cur and not switched and (why := move_problem(root, old, cur)):
        raise GitError(f"not accepted: {main} at {why}. Only a forward move is accepted; nothing changed. Put "
                       f"{main} back at {old[:9]} or past it, or, if the owner means it, the owner deletes "
                       f"{ownerstate.main_file(root)} in their own terminal and the next merge records {main}")
    was = f" (was {branch} at {old[:9]})" if switched else f" (was {old[:9]})" if old and old != cur else ""
    if owner.chat_role():
        if old == cur and not switched:
            return f"{main} is already accepted at {cur[:9]}"
        by, reason = owner.who(), " ".join((reason or "").split()) or owner.NO_REASON
        if old and not switched:
            info = range_info(root, old, cur)
        else:                                   # nothing recorded yet, or a new trunk
            info = {"old": old or "", "new": cur, "count": 0, "commits": [], "authors": [], "paths": []}
        ownerstate.record_main(root, cur)
        _seen(root, cfg, "main_accepted", info, by=by, post=True, reason=reason)
        from agentrykit._ccommon import iso
        from agentrykit.projects import _audit
        _audit(root, {"at": iso(), "by": by, "verb": "merge --accept-main", "args": [reason], "ticket": "",
                      "before": {"main": main, "sha": old or "", "branch": branch or ""},
                      "after": {"sha": cur, "commits": [c for c, _ in info["commits"]][:200]}})
        return f"{main} accepted at {cur[:9]}{was} by {by}; listed for the owner"
    ownerstate.record_main(root, cur)
    ownerstate.clear_accepted(root)
    log_event(root, "main_accepted", old=old or "", new=cur, by="owner")
    return f"{main} accepted at {cur[:9]}{was}"


def sync_remote(root: Path, cfg: dict | None = None) -> str:
    """`ak merge --sync-remote`: fetch <merge.remote> <main> and fast-forward local main to it (merge commits kept,
    never a rebase), then record it as accepted, logged with who ran it (any chat may). Refused, changing
    nothing, when it is not a fast-forward or the recorded main is not behind it (move_problem)."""
    from agentrykit import owner
    cfg = cfg if cfg is not None else load_config(root)
    main = ownerstate.trunk(root)
    remote = str(cfg_get(cfg, "merge.remote", "origin") or "origin")
    if (was := ownerstate.recorded_branch(root)) and was != main:
        raise GitError(f"the trunk changed from {was} to {main}: run `ak merge --accept-main` first")
    if why := owner.refusal("ak merge --sync-remote", root=root):        # strict mode only
        raise GitError(why)
    git("fetch", "--quiet", remote, main, cwd=root)
    up = git("rev-parse", f"refs/remotes/{remote}/{main}^{{commit}}", cwd=root)
    cur = git("rev-parse", main, cwd=root)
    rec = ownerstate.recorded_main(root) or cur
    if cur == up and rec == cur:
        return f"{main} is already at {remote}/{main} ({cur[:9]})"
    if not _is_ancestor(root, cur, up):
        here = git("rev-list", "--count", f"{remote}/{main}..{main}", cwd=root)
        there = git("rev-list", "--count", f"{main}..{remote}/{main}", cwd=root)
        raise GitError(f"{main} is not a fast-forward of {remote}/{main}: {here} commit(s) only here "
                       f"(`git log {remote}/{main}..{main}`), {there} only on the remote "
                       f"(`git log {main}..{remote}/{main}`). Nothing changed; the owner merges them by hand "
                       "(never a rebase of commits already on the remote) and runs `ak merge --accept-main`")
    if rec != up and (why := move_problem(root, rec, up)):
        raise GitError(f"not synced: {remote}/{main} at {why}. Nothing changed; only a forward move is accepted")
    if cur != up:
        advance_main(root, main, up, cur)       # fast-forward only: the remote's merge commits stay as they are
    ownerstate.record_main(root, up)
    info = range_info(root, rec, up)
    _seen(root, cfg, "main_synced", info, by="owner" if not owner.chat_role() else owner.who())
    return (f"{main} synced to {remote}/{main} at {up[:9]}: {info['count']} commit(s) by "
            f"{', '.join(info['authors']) or 'nobody'}")


def diff_names(root: Path, main: str, tip: str) -> list[str]:
    """Every path the branch changes against main, deletions and both sides of a rename included."""
    out = git("diff", "--name-only", "--no-renames", f"{main}...{tip}", cwd=root)
    return [f for f in out.splitlines() if f]


def owner_problem(root: Path, ticket: str, main: str, tip: str, *, chat: bool | None = None) -> str | None:
    """What a chat may not land without the owner's signed approval of `tip`. None = fine. `chat`: who asks
    (None: this process; akd runs as the owner but lands a chat's request, so it says chat=True)."""
    if not (chat if chat is not None else not _human()):
        return None
    try:
        main_cfg = load_config(root)        # main's checkout, never the branch's: a branch cannot shrink the list
    except Exception:  # noqa: BLE001 - no readable config: the fixed list still holds
        main_cfg = None
    prot = ownerstate.protected_paths(diff_names(root, main, tip), main_cfg)
    t: dict = {}
    try:
        from agentrykit.board import board_for
        t = board_for(root).get(ticket)
    except Exception:
        t = {}
    waits = bool(t.get("needs_owner")) and t.get("status") == "review"
    if not prot and not waits:
        return None
    from agentrykit import web
    d = t.get("decision") or {}
    if t and web.decision_ok(t) and d.get("verdict") == "approve" and d.get("head") == tip:
        return None
    if chat is None:                # 47 mode: the top chat lands it too, logged and listed for the owner
        from agentrykit import board as B, owner
        # the owner's signed review of a protected diff is an approval gate, not a terminal check
        if owner.chat_role() and owner.owner_only("ak merge", root=root) is None:
            by = f"{owner.top_chat_role() or owner.chat_role()} (47 mode)"
            log_event(root, "owner_merge_47", ticket=ticket, tip=tip, paths=prot, by=by)
            ownerstate.add_accepted(root, {"kind": "merge_47", "at": B.now(), "by": by, "ticket": ticket,
                                           "new": tip, "paths": prot})
            return None
    what = (f"{ticket} changes {', '.join(prot)}, which only the owner lands" if prot
            else f"{ticket} is in review waiting for the owner")
    return (f"{what}: ak merge from a chat needs the owner's signed approval of this commit ({tip[:9]}). "
            f"Ask with `ak board set {ticket} --status review --ask-owner`, or the owner runs ak merge")


def untracked_files(wt: Path) -> list[str]:
    """Files git does not track and .gitignore does not cover: the gate sees them, main never gets them."""
    return [f for f in git("ls-files", "--others", "--exclude-standard", cwd=wt).splitlines() if f]


def ignored_by_branch(wt: Path, main: str) -> list[str]:
    """Files hidden by a plain name this branch added to a .gitignore (`newmod.py`): the gate imports them, main
    never gets them (TEAM-1). Wildcards and folders (`*.log`, `__pycache__/`, `.venv/`) are build output; a line
    main already has is main's own choice."""
    names = [f for f in git("ls-files", "--others", "--ignored", "--exclude-standard", "--directory",
                            cwd=wt).splitlines() if f and not f.endswith("/")]
    if not names:
        return []
    r = subprocess.run(["git", "check-ignore", "-v", "-z", "--stdin"], cwd=wt, input="\0".join(names) + "\0",
                       capture_output=True, text=True)
    f = r.stdout.split("\0")
    out, mains = [], {}
    for src, _, pat, path in zip(f[0::4], f[1::4], f[2::4], f[3::4]):
        if Path(src).name != ".gitignore" or Path(src).is_absolute() or pat.startswith("!") \
                or any(c in pat for c in "*?[") or pat.endswith("/"):
            continue
        if src not in mains:
            m = subprocess.run(["git", "show", f"{main}:{src}"], cwd=wt, capture_output=True, text=True)
            mains[src] = {x.strip() for x in m.stdout.splitlines()} if m.returncode == 0 else set()
        if pat.strip() not in mains[src]:
            out.append(path)
    return out


def _ticket_of(branch: str) -> str:
    return branch.removeprefix(BRANCH_PREFIX)


# ---------------------------------------------------------------- single ticket

CODE_NAMES = {OK: "MERGED", RED: "RED", CONFLICT: "CONFLICT", CANNOT: "CANNOT", FROZEN: "FROZEN", TIMEOUT: "TIMEOUT",
              PARKED: "PARKED"}


def record_result(root: Path, who: str, res: "Result | None", error: str = "") -> None:
    """Every merge outcome, one line in logs/merge-results.log plus a `merge_result` event, so a merge run
    in the background never ends silently (a conflict or a refusal is as visible as a green merge)."""
    code = CODE_NAMES.get(res.code, str(res.code)) if res else "ERROR"
    first = (res.message.splitlines() or [""])[0] if res else error
    log_event(root, "merge_result", who=who, result=code, message=first[:300])
    f = state_dir(root) / "logs" / "merge-results.log"
    with contextlib.suppress(OSError):
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open("a") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M')} {who}: {code} {first[:300]}\n")


def merge_one(root: Path, wt: Path, **kw) -> Result:
    """Land one ticket branch (see _merge_one); the outcome always goes to the results log."""
    who = wt.name
    with contextlib.suppress(Exception):
        who = _ticket_of(git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt))
    mark = _mark_pending(root, who)
    try:
        while True:
            try:
                res = _merge_one(root, wt, **kw)
            except slots.HandedOff as h:     # queued behind a merge that gated this ticket in its batch
                if not h.value.get("main_red"):
                    res = batch_result(root, who, h.value)
                    break
                red = MainRed(h.value["main_red"], h.value.get("tests") or [], h.value.get("tickets") or [who])
            except MainRed as e:
                red = e
            else:
                break
            # main is red on the batch's failed tests: out of the gate slot and its queue until main moves
            wait_main_fix(root, cfg_get(kw.get("cfg") or load_config(root), "project.main_branch", "main"), red)
            kw["pre_gate"] = False
    except BaseException as e:
        record_result(root, who, None, f"{type(e).__name__}: {e}")
        raise
    finally:
        _unmark_pending(mark)
    record_result(root, who, res)
    return res


# ---------------------------------------------------------------- a merge that died
# merge_one writes <state>/merges/<ticket>.json (its pid and start time) and removes it on any Python exit. A
# SIGKILL, or a SIGTERM/SIGHUP when the chat that started a background `ak merge` retires, leaves the file: the
# watcher (reap_dead_merges) then notes it on the ticket and starts `ak merge --ticket` again, detached.

MAX_REQUEUES = 2


def _proc_start(pid: int) -> str | None:
    from agentrykit import akd
    info = akd.proc_info(pid)
    return info[1] if info else None


def _mark_pending(root: Path, ticket: str) -> Path | None:
    from agentrykit import owner
    try:
        role = owner.chat_role()
    except Exception:  # noqa: BLE001 - unknown: re-queue as a chat, the safe side of owner_problem
        role = "chat"
    rec = {"pid": os.getpid(), "start": _proc_start(os.getpid()), "ticket": ticket, "role": role,
           "requeues": int(os.environ.get("AK_MERGE_REQUEUES", "0") or 0), "since": time.strftime("%Y-%m-%dT%H:%M:%S")}
    f = state_dir(root) / "merges" / f"{ticket}.json"
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(f".{f.name}.{os.getpid()}")
        tmp.write_text(json.dumps(rec))
        os.replace(tmp, f)
        return f
    except OSError:
        return None


def _unmark_pending(f: Path | None) -> None:
    """Remove the record if it is still this process's (a second ak merge of the ticket may have replaced it)."""
    with contextlib.suppress(OSError, ValueError):
        if f and json.loads(f.read_text()).get("pid") == os.getpid():
            f.unlink()


_spawned: list[subprocess.Popen] = []      # the watcher is long-lived; an exited child must be waited for


def _reap_spawned() -> None:
    """Wait for the respawned merges that have ended, so none stays a zombie under the watcher."""
    _spawned[:] = [p for p in _spawned if p.poll() is None]


def _spawn_merge(root: Path, ticket: str, env: dict) -> int:
    _reap_spawned()
    log = state_dir(root) / "logs" / f"requeue-merge-{ticket}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as fh:
        p = subprocess.Popen([sys.executable, "-m", "agentrykit", "merge", "--ticket", ticket], cwd=root, env=env,
                             stdin=subprocess.DEVNULL, stdout=fh, stderr=fh, start_new_session=True)
    _spawned.append(p)
    return p.pid


def reap_dead_merges(root: Path, cfg: dict | None = None, *, spawn: Callable[[str, dict], int] | None = None) -> list[str]:
    """Tickets whose `ak merge` died without a result: each gets a board note and a fresh detached `ak merge
    --ticket` (as the same chat role, so owner_problem still applies), at most MAX_REQUEUES times in a row."""
    cfg = cfg if cfg is not None else load_config(root)
    main = cfg_get(cfg, "project.main_branch", "main")
    _reap_spawned()                                     # every pass, not only when it spawns again
    spawn = spawn or (lambda t, env: _spawn_merge(root, t, env))
    d = state_dir(root) / "merges"
    done: list[str] = []
    for f in sorted(d.glob("*.json")) if d.is_dir() else []:
        try:
            rec = json.loads(f.read_text())
            pid = int(rec["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        start = _proc_start(pid)
        if start is not None and rec.get("start") in (None, start):
            continue                                    # still running (same pid, same start time)
        claim = f.with_name(f".{f.name}.reaped")
        try:
            os.rename(f, claim)                         # one reaper wins
        except FileNotFoundError:
            continue
        ticket = str(rec.get("ticket") or f.stem)
        branch = ticket_branch(ticket)
        landed = subprocess.run(["git", "merge-base", "--is-ancestor", branch, main], cwd=root,
                                capture_output=True).returncode
        with contextlib.suppress(OSError):
            claim.unlink()
        if landed != 1:                                 # 0: on main already; else no such branch
            log_event(root, "merge_died", ticket=ticket, pid=pid, requeued=False, why="landed or no branch")
            continue
        n = int(rec.get("requeues") or 0)
        head = f"ak merge (pid {pid}, started {rec.get('since', '?')}) died without a result"
        if n >= MAX_REQUEUES:
            log_event(root, "merge_died", ticket=ticket, pid=pid, requeued=False, why=f"died {n + 1} times")
            board_note(root, ticket, f"{head}, {n + 1} times in a row; not re-queued: run ak merge --ticket {ticket}")
            done.append(ticket)
            continue
        env = {k: v for k, v in os.environ.items()
               if k not in ("AGENTRYKIT_ROLE", "AK_GATE", "AK_MACHINE_GATE", "AK_GATE_WORKERS", "AK_GATE_BASE")}
        env.update(PYTHONPATH=_kit_path(), AK_MERGE_REQUEUES=str(n + 1), AGENTRYKIT_TICKET=ticket)
        if rec.get("role"):
            env["AGENTRYKIT_ROLE"] = rec["role"]
        try:
            new = spawn(ticket, env)
        except OSError as e:
            log_event(root, "merge_died", ticket=ticket, pid=pid, requeued=False, why=str(e))
            board_note(root, ticket, f"{head}; re-queueing it failed ({e}): run ak merge --ticket {ticket}")
            done.append(ticket)
            continue
        log_event(root, "merge_died", ticket=ticket, pid=pid, requeued=True, new_pid=new)
        board_note(root, ticket, f"{head} (its chat retired, or it was killed); re-queued it: ak merge --ticket "
                                 f"{ticket} (pid {new}, log logs/requeue-merge-{ticket}.log)")
        done.append(ticket)
    return done


def _kit_path() -> str:
    kit = str(Path(__file__).resolve().parent.parent)
    cur = os.environ.get("PYTHONPATH", "")
    return kit if not cur else f"{kit}{os.pathsep}{cur}"


def _merge_one(root: Path, wt: Path, *, cfg: dict | None = None, pre_gate: bool = True,
               priority: int = 0, wait_max: float | None = None,
               allow_untracked: frozenset[str] | set[str] = frozenset(),
               park: Callable[[], str | None] | None = None) -> Result:
    """`allow_untracked`: untracked files known not to be the ticket's (what `ak do`'s setup step made).
    `park`: called instead of queueing when the gate is busy; its message -> Result(PARKED), None = wait."""
    cfg = cfg if cfg is not None else load_config(root)
    main = cfg_get(cfg, "project.main_branch", "main")
    gate = cfg_get(cfg, "commands.gate", "") or ""
    if not gate:
        return Result(CANNOT, "no gate configured (commands.gate); set one with `ak config set commands.gate ...`")
    if not trust.allowed(root, cfg, "commands.gate"):
        return Result(CANNOT, trust.refusal("commands.gate"))
    mode = cfg_get(cfg, "merge.mode", "local") or "local"
    if mode == "pr":
        why = pr_mode_problem(cfg, root)
        if why:
            return Result(CANNOT, why)
    branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt)
    if branch in ("HEAD", main):
        return Result(CANNOT, f"run ak merge from a ticket branch, not {branch}")
    why = is_frozen(root, branch)
    if why:
        return Result(FROZEN, f"merges are frozen: {why}")
    if git("status", "--porcelain", "--untracked-files=no", cwd=wt):
        return Result(CANNOT, "commit or stash your changes first (tracked files are modified)")
    stray = [f for f in untracked_files(wt) + ignored_by_branch(wt, main) if f not in allow_untracked]
    if stray:
        return Result(CANNOT, f"untracked files: {', '.join(stray[:10])}{', …' if len(stray) > 10 else ''}. "
                              "The gate would test them but they would not land. `git add` and commit them "
                              "(or delete them), then ak merge again.")
    ticket = _ticket_of(branch)
    tip = git("rev-parse", "HEAD", cwd=wt)
    why = owner_problem(root, ticket, main, tip) or (
        (main_problem(root) or _dirty_before_gate(root, main, [tip])) if mode != "pr" else None)
    if why:
        return _report(root, ticket, Result(CANNOT, why))
    logs = state_dir(root) / "logs"
    stamp = time.strftime("%Y%m%d-%H%M%S")

    # 1. pre-gate, outside any lock: cheap failures should not hold the queue
    pg = cfg_get(cfg, "commands.pre_gate", "") or ""
    if pre_gate and pg:
        files = changed_files(wt, main)
        cmd = pg.replace("{files}", " ".join(shlex.quote(f) for f in files)) if "{files}" in pg else pg
        if files or "{files}" not in pg:
            rc, tail = pre_gate_run(root, cfg, ticket, cmd, wt, logs / f"pregate-{ticket}-{stamp}.log")
            if rc:
                log_event(root, "pre_gate_failed", ticket=ticket, rc=rc)
                return _report(root, ticket, Result(RED, f"pre-gate failed ({rc}):\n{tail}", failed=[ticket]))

    # 2-5 under the gate slot. If main moves while the gate runs (someone landed outside
    # the queue), rebase onto the new main and gate again, merge.rebase_retries times.
    pre_merge_hook(root, cfg, wt, ticket, branch, logs, stamp)
    retries = int(cfg_get(cfg, "merge.rebase_retries", 2) or 0)
    names = diff_names(root, main, tip)
    fast = mode != "pr" and fast_lane(root, names)
    batch = not fast and mode != "pr" and batching(cfg)
    if park is not None and not fast and gate_busy(root, cfg):
        msg = park()
        if msg is not None:
            return Result(PARKED, msg)
    if not fast and slots.holders(root, "gate"):
        print(f"ak merge: {ticket} queued for the gate slot (ak slot status). Queue time is not gate time: "
              "commands.gate_timeout_min starts with the gate itself; --wait-max limits the wait", file=sys.stderr)
    held = (land_lock(root) if fast else
            slots.acquire(root, "gate", cfg, priority=priority, label=f"merge {ticket}", wait_max=wait_max,
                          extra={"batch": {"ticket": ticket, "branch": branch, "tip": tip}} if batch else None,
                          handoff=(lambda: batch_handoff(root, ticket)) if batch else None))
    with held as idx:
        try:
            with gating([ticket]):
                return _gate_one(root, cfg, wt, ticket, branch, tip, main, mode, fast, batch, names, retries,
                                 logs, stamp, idx)
        finally:
            clear_candidate(root, idx)


def gate_busy(root: Path, cfg: dict) -> bool:
    """Would an `ak merge` queue now: every gate slot held, or others already waiting."""
    return len(slots.holders(root, "gate")) >= slots.slot_count(cfg, "gate") or bool(slots.queued(root, "gate"))


# ---------------------------------------------------------------- park: the merge runs without its chat

PARK_LOG = "parked-merge-{ticket}.log"


def park_merge(root: Path, wt: Path, ticket: str, note: str = "", *, spawn=None) -> str | None:
    """The chat's only step left is its queued merge: the ticket goes to `parked` (dispatch neither counts nor
    restarts it once the chat retires) and a detached `ak merge --parked-run` waits for the gate in its place.
    None = not parked (no such ticket on the board, or the board refused): the chat waits as before."""
    from agentrykit.board import board_for
    try:
        board_for(root).update(ticket, status="parked", by="ak merge",
                               note="parked (waiting on its queued merge): the merge runs without its chat; "
                                    "green -> review, red -> requeued for a fresh chat")
    except Exception:  # noqa: BLE001 - not a board ticket (or held): nothing to report the outcome to
        return None
    cmd = [sys.executable, "-m", "agentrykit", "merge", "--ticket", ticket, "--no-pre-gate", "--parked-run"]
    cmd += ["--note", note] if note else []
    from agentrykit.launch import _kit_pythonpath
    log = state_dir(root) / "logs" / PARK_LOG.format(ticket=ticket)
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as out:
        p = (spawn or subprocess.Popen)(cmd, cwd=str(wt), start_new_session=True, stdin=subprocess.DEVNULL,
                                        stdout=out, stderr=subprocess.STDOUT,
                                        env={**os.environ, "AGENTRYKIT_TICKET": ticket,
                                             "PYTHONPATH": _kit_pythonpath()})
    if isinstance(p, subprocess.Popen):   # parked from the long-lived watcher too: wait for it when it ends
        _reap_spawned()
        _spawned.append(p)
    log_event(root, "merge_parked", ticket=ticket, pid=getattr(p, "pid", 0))
    return (f"ak merge: the gate is busy, so {ticket} is parked: its merge waits in the queue without this chat "
            f"(log: {log}). Green sets the ticket to review, red requeues it for a fresh chat. "
            "This chat is done: run `ak retire` now.")


def finish_parked(root: Path, ticket: str, res: Result, note: str = "") -> None:
    """A parked merge's outcome on its ticket. Only a ticket still parked moves; one moved on meanwhile
    (requeued by hand, a fresh chat on it) just gets the note."""
    from agentrykit.board import board_for
    b = board_for(root)
    code = CODE_NAMES.get(res.code, str(res.code))
    first = (res.message.splitlines() or [""])[0][:300]
    if b.get(ticket).get("status") != "parked":
        b.update(ticket, by="ak merge", note=f"its parked merge: {code}: {first}")
    elif res.code == OK:
        b.update(ticket, status="review", by="ak merge",
                 note=f"its parked merge landed{f' ({res.head[:12]})' if res.head else ''}" + (f"; {note}" if note else ""))
    elif res.code == FROZEN:
        b.update(ticket, status="blocked", by="ak merge",
                 note=f"its parked merge: {code}: {first}; `ak board requeue {ticket}` once merges reopen")
    else:
        b.requeue(ticket, by="ak merge", note=f"its parked merge: {code}: {first}; a fresh chat fixes it "
                                              f"(`ak merge --log --ticket {ticket}` shows a red gate)")


def _parked_run(root: Path, ticket: str, note: str, pre_gate: bool) -> int:
    """The detached half of `--park`: merge, then put the outcome on the ticket whatever happened."""
    res = None
    try:
        wt = ticket_worktree(root, ticket)
        res = (merge_one(root, wt, pre_gate=pre_gate) if wt else
               Result(CANNOT, f"no worktree or branch for {ticket}"))
    except Exception as e:  # noqa: BLE001 - a crash must still reach the ticket, or it stays parked for ever
        res = Result(CANNOT, f"{type(e).__name__}: {e}")
    finally:
        finish_parked(root, ticket, res or Result(CANNOT, "interrupted"), note)
    print(res.message, file=sys.stdout if res.code == OK else sys.stderr)
    return res.code


def _gate_one(root: Path, cfg: dict, wt: Path, ticket: str, branch: str, tip: str, main: str, mode: str,
              fast: bool, batch: bool, names: list[str], retries: int, logs: Path, stamp: str,
              idx: int | None) -> Result:
    """Under the gate slot `idx` (or the land lock, fast lane): gate and land one ticket, or the batch it claims,
    or, while another gate of this project runs, a train stacked on what that gate tests."""
    if not fast and mode != "pr" and not _is_ancestor(root, tip, main):
        if batch and ticket in timed_out_lately(root, cfg):
            print(f"ak merge: a gate timed out on {ticket} lately, so it gates alone "
                  "(merge.timeout_cooloff_min)", file=sys.stderr)
            batch = False
        claims = claim_batch(root, cfg, ticket) if batch else []
        if claims or stack_candidate(root, idx):
            return _merge_batch(root, cfg, ticket, branch, claims, logs, stamp, idx)
    runs = secs = 0
    gated_on = None   # the main the last green gate run was on
    kept = kept_names(root, main, tip)
    tier, why = ("fast", "") if fast else gate_tier(root, cfg, names, kept)
    if why:
        print(f"ak merge: {ticket} gate tier {tier}: {why}", file=sys.stderr)
    base = main
    if mode == "pr":  # the PR targets the remote's main: rebase onto that when it can be fetched
        remote = cfg_get(cfg, "merge.remote", "origin") or "origin"
        if subprocess.run(["git", "fetch", "--quiet", remote, main], cwd=wt,
                          capture_output=True).returncode == 0:
            base = f"{remote}/{main}"
    while True:
        if mode != "pr" and (why := main_problem(root)):
            return _report(root, ticket, Result(CANNOT, why, gate_runs=runs))
        old = git("rev-parse", base, cwd=root)
        how = sync_how(wt, base)
        files = rebase_onto(wt, base)
        if files is not None:
            log_event(root, "conflict", ticket=ticket, files=files)
            back_to_worker(root, ticket, main, files, rebase=how)
            return Result(CONFLICT, conflict_message(main, files, rebase=how), conflicts=[ticket],
                          gate_runs=runs)
        head = git("rev-parse", "HEAD", cwd=wt)
        if head == old:
            return Result(CANNOT, f"nothing to merge: {branch} has no commits beyond {base}")
        if not fast and not (gated_on and fast_lane_moved(root, gated_on, old, diff_paths(root, old, head))):
            t0 = time.monotonic()
            glog = logs / f"gate-{ticket}-{stamp}.log"
            mins = float(cfg_get(cfg, "commands.gate_timeout_min", 60))
            publish_candidate(root, idx, old, head, [ticket])
            cmd = tier_command(cfg, tier, kept, wt)
            if gated_on:   # green on gated_on, then main moved by commits touching the ticket's files
                delta, dwhy = delta_command(root, cfg, wt, gated_on, old)
                print(f"ak merge: {dwhy}" if delta else f"ak merge: {main} moved during the gate; gating again in "
                      f"full ({dwhy})", file=sys.stderr)
                if delta:
                    log_event(root, "delta_gate", tickets=[ticket], base=gated_on, main=old, cmd=delta)
                    cmd = delta
            try:
                rc, tail = gate_run(cfg, root, cmd, wt, mins, glog, base=old, head=head)
            except TreeMoved as e:
                return _report(root, ticket, Result(CANNOT, f"{e}; nothing landed: commit, then ak merge again", gate_runs=runs))
            secs = round(time.monotonic() - t0)
            runs += 1
            if timed_out(rc, tail):
                log_event(root, "gate_timeout", tickets=[ticket], secs=secs, log=str(glog),
                          load=round(os.getloadavg()[0], 1))
                return _report(root, ticket, Result(TIMEOUT, timeout_message(mins, glog), gate_runs=runs))
            if rc:
                if mode != "pr" and (bad := _single_main_red(root, cfg, old, glog, logs / f"gate-mainrerun-{ticket}-"
                                                              f"{stamp}.log", mins, idx)):
                    raise main_red(root, main, old, bad, [ticket], glog,
                                   f"{ticket} is not red: it waits for a fix to land on {main}, then gates again",
                                   runs)
                log_event(root, "gate_failed", tickets=[ticket], rc=rc, secs=secs, log=str(glog))
                return _report(root, ticket, Result(RED, f"gate failed ({rc}) after {secs}s, log {glog}:\n{tail}",
                                                    failed=[ticket], gate_runs=runs))
            gated_on = old
            landed = git("rev-parse", "HEAD", cwd=wt)
            if landed != head:
                now = git("rev-parse", base, cwd=root)
                if mode != "pr" and now == landed:
                    head = landed  # the gate rebased onto a newer main and landed that (see advance_main)
                elif now == old or not _is_ancestor(root, now, landed):     # else the gate rebased: the retry below
                    return _report(root, ticket, Result(CANNOT, f"the branch moved while its gate ran ({head[:9]} -> "
                                                        f"{landed[:9]}); nothing landed: ak merge again", gate_runs=runs))
            if mode == "pr":
                return open_pr(root, wt, cfg, ticket, branch, main, head, secs, runs)
        try:
            with contextlib.nullcontext() if fast else land_lock(root):
                advance_main(root, main, head, old)
                ownerstate.record_main(root, head)
                record_gated(root, old, head)
        except GitError as e:
            if git("rev-parse", main, cwd=root) != old and runs <= retries:
                log_event(root, "rebase_retry", ticket=ticket, run=runs)
                continue
            return _report(root, ticket, Result(CANNOT, str(e), gate_runs=runs))   # on the ticket too
        log_event(root, "merged", tickets=[ticket], head=head, secs=secs, gate_runs=runs, fast_lane=fast,
                  gate_tier=tier)
        maincheck.kick(root, cfg)
        how = ("fast lane: no gate, only fast-lane paths" if fast else
               f"{'slim gate' if tier == 'slim' else 'gate'} {secs}s")
        return _report(root, ticket, Result(OK, f"merged {ticket} -> {main} @ {head[:9]} ({how})",
                                            merged=[ticket], gate_runs=runs, head=head))


# ---------------------------------------------------------------- conflicts

def conflicted_files(cwd: Path) -> list[str]:
    out = git("diff", "--name-only", "--diff-filter=U", cwd=cwd, check=False)
    return [f for f in out.splitlines() if f]


def has_merges(wt: Path, main: str) -> bool:
    """The branch has merge commits of its own (e.g. it merged a diverged origin main): never linearise it."""
    return bool(git("rev-list", "--merges", "-n1", f"{main}..HEAD", cwd=wt, check=False).strip())


def sync_how(wt: Path, main: str) -> str:
    """The command the worker runs to bring the branch up to main, matching the path rebase_onto takes."""
    return f"git merge {main}" if has_merges(wt, main) else f"git rebase {main}"


def rebase_onto(wt: Path, main: str) -> list[str] | None:
    """Bring the worktree's branch up to main. None = clean; else the conflicted files
    (the rebase or merge is aborted, so the branch is exactly as it was). Main already in the branch: nothing
    to do, it lands as a fast-forward. A branch with merge commits is merged with main, not rebased (a rebase
    would replay every commit it merged, e.g. a diverged origin main, one by one)."""
    if _is_ancestor(wt, main, "HEAD"):
        return None
    merging = has_merges(wt, main)
    cmd = ["git", "merge", "--quiet", "--no-edit", main] if merging else ["git", "rebase", "--quiet", main]
    r = subprocess.run(cmd, cwd=wt, capture_output=True, text=True)
    if not r.returncode:
        return None
    files = conflicted_files(wt)
    subprocess.run(["git", "merge" if merging else "rebase", "--abort"], cwd=wt, capture_output=True)
    return files or [f"(no file listed; git said: {(r.stderr or r.stdout).strip().splitlines()[-1:]})"]


def conflict_message(main: str, files: list[str], *, rebase: str = "") -> str:
    """`rebase`: the command the worker runs to see the conflict (strict tier: its clone's main is the agent
    mirror's, so it fetches first)."""
    rebase = rebase or f"git rebase {main}"
    return (f"conflicts with {main} in: {', '.join(files)}\n"
            f"Back to the worker: `{rebase}` in the ticket's worktree, resolve those files, "
            f"commit, then ak merge again.")


def back_to_worker(root: Path, ticket: str, main: str, files: list[str], *, rebase: str = "") -> None:
    """Hand a real conflict back to whoever owns the ticket. A live worker (in-progress) sees
    the note and ak merge's exit 2; a ticket already in review (its worker gone) is requeued,
    so the dispatcher starts a worker on the same branch with the conflict listed."""
    text = "ak merge: " + conflict_message(main, files, rebase=rebase).replace("\n", " ")
    try:
        from agentrykit.board import board_for  # type: ignore
        b = board_for(root)
        if b.get(ticket).get("status") == "review":
            b.requeue(ticket, note=text, by="ak")
        else:
            b.update(ticket, note=text, by="ak")
    except Exception:
        pass


# ---------------------------------------------------------------- PR mode

def pr_mode_problem(cfg: dict, root: Path) -> str | None:
    """Why PR mode cannot run, or None. Pushing is still the owner's call (approvals.push): off only when the
    repo config and the owner's own copy (ownerstate) both say false."""
    if ownerstate.effective_approvals(root, cfg_get(cfg, "approvals", {}) or {}).get("push", True):
        return ("merge.mode = pr pushes the ticket branch, and approvals.push is true; the owner allows it "
                "with `ak config set approvals.push false`")
    if not shutil.which("gh"):
        return "merge.mode = pr needs the GitHub CLI (gh) on PATH, signed in (`gh auth login`)"
    return None


def _ticket_title(root: Path, ticket: str, wt: Path) -> str:
    try:
        from agentrykit.board import board_for  # type: ignore
        return f"{ticket}: {board_for(root).get(ticket)['title']}"
    except Exception:
        return git("log", "-1", "--format=%s", cwd=wt)


def open_pr(root: Path, wt: Path, cfg: dict, ticket: str, branch: str, main: str, head: str,
            secs: int, runs: int, src: str = "") -> Result:
    """Push the gated branch and open (or update) its PR. main is never touched; merging the
    PR stays with the people who review it on GitHub. `src`: push this sha instead of the local branch (the
    strict tier pushes the gated candidate from the owner's repo)."""
    remote = cfg_get(cfg, "merge.remote", "origin") or "origin"
    spec = f"{src}:refs/heads/{branch}" if src else f"{branch}:{branch}"
    r = subprocess.run(["git", "push", "--quiet", "--force-with-lease", remote, spec],
                       cwd=wt, capture_output=True, text=True)
    if r.returncode:
        return Result(CANNOT, f"push to {remote} failed: {(r.stderr or r.stdout).strip()}", gate_runs=runs)
    v = subprocess.run(["gh", "pr", "view", branch, "--json", "url", "--jq", ".url"],
                       cwd=wt, capture_output=True, text=True)
    url = v.stdout.strip() if v.returncode == 0 else ""
    verb = "updated"
    if not url:
        body = (f"Ticket {ticket}. Gate `{cfg_get(cfg, 'commands.gate', '')}` passed in {secs}s on "
                f"{head[:9]}, rebased onto {main}.\n\nOpened by `ak merge` (merge.mode = pr).")
        c = subprocess.run(["gh", "pr", "create", "--base", main, "--head", branch,
                            "--title", _ticket_title(root, ticket, wt), "--body", body],
                           cwd=wt, capture_output=True, text=True)
        if c.returncode:
            return Result(CANNOT, f"gh pr create failed: {(c.stderr or c.stdout).strip()}", gate_runs=runs)
        url = (c.stdout.strip().splitlines() or [""])[-1]
        verb = "opened"
    log_event(root, "pr_opened", ticket=ticket, url=url, head=head, secs=secs, gate_runs=runs)
    return _report(root, ticket, Result(OK, f"PR {verb} for {ticket}: {url} (gate {secs}s; {main} untouched)",
                                        gate_runs=runs, head=head, pr_url=url))


def _report(root: Path, ticket: str, res: Result) -> Result:
    board_note(root, ticket, "ak merge: " + res.message.splitlines()[0])
    if res.code == OK:   # a blocked ticket (`ak do` kept its branch) whose branch landed is not blocked any more
        try:
            from agentrykit.board import board_for
            b = board_for(root)
            if b.get(ticket)["status"] == "blocked":
                b.update(ticket, status="review" if res.pr_url else "done", by="ak merge",
                         note="its branch landed through the gate")
        except Exception:  # noqa: BLE001 - no such ticket on the board: the merge stands
            pass
    return res


# ---------------------------------------------------------------- red batch: re-run the failed tests first

FLAKE_MAX_TESTS = 5        # more failed tests than this is no flake: bisect at once
_FAILED_RE = re.compile(r"^(?:FAILED|ERROR) (\S+::\S+)", re.M)


def failed_tests(text: str) -> list[str]:
    """The test ids a red gate log names in pytest's summary (FAILED/ERROR path::name), in order, once each.
    A collection error (no ::) names no test."""
    return list(dict.fromkeys(_FAILED_RE.findall(text)))


_PYTEST_MOD_RE = re.compile(r"(?:^|(?<=\s))(\S+\s+-m\s+pytest)(?=\s|$)")   # `python3 -m pytest`
_PYTEST_BARE_RE = re.compile(r"(?:^|(?<=\s))(?<!-m )pytest(?=\s|$)")          # the `pytest` entry point


def gate_pytest_form(cfg: dict) -> str:
    """The `<python> -m pytest` the gate (commands.gate, else gate_slim) runs pytest with; "" = it does not."""
    for key in ("commands.gate", "commands.gate_slim"):
        m = _PYTEST_MOD_RE.search(cfg_get(cfg, key, "") or "")
        if m:
            return m.group(1)
    return ""


def bare_pytest(cmd: str) -> bool:
    """`cmd` runs pytest through its entry point (`pytest ...`), not `<python> -m pytest`."""
    return bool(_PYTEST_BARE_RE.search(cmd or ""))


def rerun_command(cfg: dict, tests: list[str]) -> str:
    """commands.gate_rerun with {tests}, else commands.targeted_test with {files}, filled with `tests`; "" = none.
    the targeted_test fallback runs pytest the way the gate does: a gate's `python3 -m pytest` puts the
    merged tree first on sys.path, a bare `pytest` entry point imports the installed package instead, so a real
    failure in the tree passed when re-run and landed as a flake."""
    cmd, key = cfg_get(cfg, "commands.gate_rerun", "") or "", "{tests}"
    if not cmd:
        cmd, key = cfg_get(cfg, "commands.targeted_test", "") or "", "{files}"
        form = gate_pytest_form(cfg)
        if form and bare_pytest(cmd):
            cmd = _PYTEST_BARE_RE.sub(lambda _: form, cmd, count=1)
    if key not in cmd:
        return ""
    return cmd.replace(key, " ".join(shlex.quote(t) for t in tests))


def rerun_allowed(root: Path, cfg: dict) -> bool:
    """commands.gate_rerun, when set, runs only once approved (ak trust)."""
    return not cfg_get(cfg, "commands.gate_rerun", "") or trust.allowed(root, cfg, "commands.gate_rerun")


def rerun_failed(cfg: dict, root: Path, cwd: Path, log: Path, rlog: Path, timeout_min: float) -> list[str]:
    """After a red gate in `cwd` (the same merged tree, untouched): re-run only the tests `log` names as failed,
    merge.flake_reruns times. Every run green = a flake: the failed tests are returned; else [] (the red stands).
    Off when merge.flake_reruns is 0, no test is named, more than FLAKE_MAX_TESTS are, or there is no command."""
    n = int(cfg_get(cfg, "merge.flake_reruns", 1) or 0)
    if n <= 0 or not rerun_allowed(root, cfg):
        return []
    try:
        tests = failed_tests(log.read_text(errors="replace"))
    except OSError:
        return []
    cmd = rerun_command(cfg, tests) if 0 < len(tests) <= FLAKE_MAX_TESTS else ""
    if not cmd:
        return []
    for i in range(n):
        print(f"ak merge: gate red on {', '.join(tests)}; re-running only {'it' if len(tests) == 1 else 'them'} "
              f"on the same merged tree ({i + 1}/{n})", file=sys.stderr)
        rc, _ = gate_run(cfg, root, cmd, cwd, timeout_min, rlog.with_name(f"{rlog.name}-{i + 1}.log"))
        if rc:
            print("ak merge: failed again: not a flake, bisecting", file=sys.stderr)
            return []
    return tests


def record_flake(root: Path, tests: list[str], tickets: list[str], log: Path) -> None:
    """One open "flaky test: <first>" board ticket per test set: a new one, or a note on the one still open."""
    title = f"flaky test: {tests[0]}" + (f" (+{len(tests) - 1} more)" if len(tests) > 1 else "")
    text = (f"{', '.join(tests)} failed in the gate of {', '.join(tickets)} and passed when re-run alone on the "
            f"same merged tree, so the batch landed. Gate log: {log}")
    print(f"ak merge: {', '.join(tests)} passed alone: a flake; landing {', '.join(tickets)}", file=sys.stderr)
    tid = ""
    try:
        from agentrykit.board import board_for
        b = board_for(root)
        open_ = [t for t in b.all() if t.get("title") == title and t.get("status") != "done"]
        if open_:
            tid = open_[0]["id"]
            b.update(tid, note=text, by="ak merge")
        else:
            tid = b.add("developer", title, details=text, priority="P2", source="ak merge", by="ak merge")["id"]
    except Exception as e:  # noqa: BLE001 - the event still shows it
        log_event(root, "gate_flake_error", error=f"{type(e).__name__}: {e}"[:300])
    log_event(root, "gate_flake", tests=tests, tickets=tickets, ticket=tid, log=str(log))


# ---------------------------------------------------------------- train + bisect

MAIN_FIX_POLL = 5.0     # seconds between looks at main while a train waits for a fix


class MainRed(Exception):
    """A red train's failed tests fail on bare main too: main is red, not the train. Nothing is bisected or
    blamed; the merge leaves the gate slot, waits for main to move (wait_main_fix) and gates the train again whole."""

    def __init__(self, sha: str, tests: list[str], tickets: list[str], runs: int = 0):
        super().__init__(f"main @ {sha[:9]} is red on {', '.join(tests)}")
        self.sha, self.tests, self.tickets, self.runs = sha, tests, tickets, runs


def main_red_tests(cfg: dict, root: Path, cwd: Path, base: str, log: Path, rlog: Path, timeout_min: float) -> list[str]:
    """The tests `log` (a red train gate) names as failed, re-run on bare main (`base`, checked out in `cwd`)
    by the flake re-run's command. Returns those the re-run names as failed again: main itself is red on them.
    [] = main passes them, or there is no way to tell (no test id named, none whose file main has, no re-run
    command, a timeout): bisect as before."""
    if not rerun_allowed(root, cfg):
        return []
    try:
        tests = failed_tests(log.read_text(errors="replace"))
    except OSError:
        return []
    git("checkout", "--quiet", "--detach", base, cwd=cwd)
    tests = [t for t in tests if (cwd / t.split("::", 1)[0]).exists()]   # a test only the train adds is not main's
    cmd = rerun_command(cfg, tests) if tests else ""
    if not cmd:
        return []
    print(f"ak merge: train red on {', '.join(tests)}; re-running {'it' if len(tests) == 1 else 'them'} on bare "
          "main before bisecting", file=sys.stderr)
    rc, tail = gate_run(cfg, root, cmd, cwd, timeout_min, rlog)
    if not rc or timed_out(rc, tail):
        return []
    try:
        again = set(failed_tests(rlog.read_text(errors="replace")))
    except OSError:
        return []
    return [t for t in tests if t in again]


def known_main_red(root: Path) -> set[str]:
    """The tests main is known red on: named by a `main_red` event with no green main check since (one on a
    commit holding that event's main). Read from events.jsonl, so it survives a restart."""
    known: dict[str, str] = {}
    for ev in read_events(root):
        if ev.get("kind") == "main_red":
            known.update({t: ev.get("main", "") for t in ev.get("tests") or []})
        elif ev.get("kind") == "main_check_green" and known:
            known = {t: m for t, m in known.items() if not (m and _is_ancestor(root, m, ev.get("sha", "")))}
    return set(known)


def all_main_red(cfg: dict, root: Path, cwd: Path, base: str, log: Path, rlog: Path, timeout_min: float) -> list[str]:
    """A one-ticket gate's red is main's own when every failure `log` names is a test known red on main
    (known_main_red) and fails again on bare main (main_red_tests, in `cwd`): those tests. [] = the ticket's red."""
    try:
        text = log.read_text(errors="replace")
    except OSError:
        return []
    tests = failed_tests(text)
    if not tests or set(failed_test_names(text)) - set(tests) or not set(tests) <= known_main_red(root):
        return []
    bad = main_red_tests(cfg, root, cwd, base, log, rlog, timeout_min)
    return bad if set(bad) == set(tests) else []


def main_red(root: Path, main: str, base: str, bad: list[str], ts: list[str], log: Path, then: str,
             runs: int = 0) -> MainRed:
    """Say main is red on `bad` (a line, event `main_red`, a note on each ticket); the MainRed to raise."""
    line = (f"ak merge: {main} is red: {', '.join(bad)} fail on bare {main} @ {base[:9]} too, so {then} "
            f"(log {log})")
    print(line, file=sys.stderr)
    log_event(root, "main_red", tests=bad, tickets=ts, main=base, log=str(log))
    for t in ts:
        board_note(root, t, line)
    return MainRed(base, bad, ts, runs)


def _single_main_red(root: Path, cfg: dict, base: str, log: Path, rlog: Path, timeout_min: float,
                     idx: int | None) -> list[str]:
    """All_main_red for a single gate, run in a scratch checkout of bare main (the ticket's worktree stays on
    its branch). Nothing known red on main = no checkout."""
    if not known_main_red(root):
        return []
    scratch = state_dir(root) / ("mainrerun-wt" if not idx else f"mainrerun-wt-{idx}")
    git("worktree", "remove", "--force", str(scratch), cwd=root, check=False)
    shutil.rmtree(scratch, ignore_errors=True)
    git("worktree", "add", "--detach", "--quiet", str(scratch), base, cwd=root)
    try:
        return all_main_red(cfg, root, scratch, base, log, rlog, timeout_min)
    finally:
        git("worktree", "remove", "--force", str(scratch), cwd=root, check=False)


def wait_main_fix(root: Path, main: str, e: MainRed) -> None:
    """Out of the gate slot and its queue, so a fix gates meanwhile: wait until main is no longer at `e.sha`."""
    while git("rev-parse", main, cwd=root) == e.sha:
        time.sleep(MAIN_FIX_POLL)
    print(f"ak merge: {main} moved; gating {', '.join(e.tickets)} again", file=sys.stderr)



def land_train(branches: list[str], *, try_set: Callable[[list[str]], tuple[str, list[str]]],
               commit: Callable[[], None], bisect: bool = True,
               timed_out: list[str] | None = None,
               pin: Callable[[list[str]], tuple[str | None, int]] | None = None,
               ) -> tuple[list[str], list[str], list[str], int]:
    """Land as many branches as pass. try_set(bs) builds main+bs and gates it, returning
    ("green"|"red"|"timeout", conflicting branches); commit() moves main to the last green build.

    Returns (merged, failed, conflicts, gate_runs). Pure control flow, so tests drive it
    with fakes. Strategy: gate the whole set; if red and bisect, split in two and land each
    half on top of whatever has already landed. A single red branch is a culprit.
    A timeout is not red: nothing more is gated (a bisect would only add load), and the timed-out set and every
    set not tried yet go to `timed_out` (to `failed` when no list is given).
    pin(bs), tried once when the whole set is red: (suspect, gate runs) when the red run's failed tests are
    pinned on one branch, and then commit() lands the rest at once and the suspect fails; (None, runs) = bisect.
    """
    merged: list[str] = []
    failed: list[str] = []
    conflicts: list[str] = []
    runs = 0
    halted = False
    timed = timed_out if timed_out is not None else failed

    def land(bs: list[str], top: bool = False) -> None:
        nonlocal runs, halted
        if not bs:
            return
        if halted:
            timed.extend(bs)
            return
        verdict, conf = try_set(bs)
        runs += 1
        for c in conf:
            if c not in conflicts:
                conflicts.append(c)
        bs = [b for b in bs if b not in conf]
        if verdict == "timeout":
            halted = True
            timed.extend(bs)
            return
        if verdict == "green":
            if bs:
                commit()
                merged.extend(bs)
            return
        if len(bs) <= 1 or not bisect:
            failed.extend(bs)
            return
        if top and pin is not None:
            suspect, n = pin(bs)
            runs += n
            if suspect:
                commit()
                merged.extend(b for b in bs if b != suspect)
                failed.append(suspect)
                return
        mid = len(bs) // 2
        land(bs[:mid])
        land(bs[mid:])

    land(list(branches), top=True)
    return merged, failed, conflicts, runs


def _run_train(root: Path, cfg: dict, branches: list[str], logs: Path, stamp: str,
               idx: int | None = None) -> dict | str:
    """Under the gate slot `idx`: merge `branches` onto main in a scratch worktree, gate, bisect on red, land the
    green. A dict (merged, failed, conflicts, timed_out, runs, conflict_files, red_logs, timeout_log, tier,
    stacked_on), or why it cannot start. The gate tier is decided on all the branches' files (gate_tier); a bisect
    half decides on its own.
    While another gate of this project runs, the train is built on top of the commit that gate tests; if
    that commit does not land, the train is built and gated again. Never on (or beside) a train that has gone red:
    while one bisects, this one waits for it to finish, so it is rebuilt once, not on every bisect step."""
    tries = int(cfg_get(cfg, "merge.rebase_retries", 2) or 0) + 2
    runs = 0
    ours: set[str] = set()   # every head this train published, so it never stacks on a gate built on one
    alone = False   # after a stacking cycle, gate on the real main
    for n in range(tries):
        wait_red(root, idx, ours)
        on = stack_candidate(root, idx, ours) if n < tries - 1 and not alone else None   # the last try: main
        try:
            with gating([_ticket_of(b) for b in branches]):
                out = _train_once(root, cfg, branches, logs, stamp, idx, on, restacks=n, ours=ours)
        except MainRed as e:
            e.runs += runs
            raise
        except Restack as e:
            runs += e.args[0] if e.args else 0
            alone = alone or isinstance(e, StackCycle)
            print(f"ak merge: {', '.join(on.get('tickets') or [])} did not land; gating "
                  f"{' '.join(_ticket_of(b) for b in branches)} again", file=sys.stderr)
            log_event(root, "restack", tickets=[_ticket_of(b) for b in branches], on=on.get("tickets"))
            continue
        if isinstance(out, dict):
            out["runs"] += runs
        return out
    return "the gates it was stacked on kept failing"   # not reached: the last try is never stacked


def _train_once(root: Path, cfg: dict, branches: list[str], logs: Path, stamp: str, idx: int | None,
                on: dict | None, restacks: int = 0, ours: set[str] | None = None) -> dict | str:
    main = cfg_get(cfg, "project.main_branch", "main")
    kept = {b: kept_names(root, main, b) for b in branches}
    names = {b: diff_names(root, main, b) for b in branches}

    def tier_of(bs: list[str]) -> tuple[str, str]:
        """The gate tier of the set `bs`: a bisect half without the risky ticket runs the slim gate."""
        return gate_tier(root, cfg, sorted({f for b in bs for f in names[b]}), sorted({f for b in bs for f in kept[b]}))
    tier, why = tier_of(branches)
    if why:
        print(f"ak merge: {' '.join(_ticket_of(b) for b in branches)} gate tier {tier} (all tickets' files): {why}",
              file=sys.stderr)
    scratch = state_dir(root) / ("train-wt" if not idx else f"train-wt-{idx}")
    if scratch.exists():
        git("worktree", "remove", "--force", str(scratch), cwd=root, check=False)
        shutil.rmtree(scratch, ignore_errors=True)
    git("worktree", "add", "--detach", "--quiet", str(scratch), main, cwd=root)
    state = {"base": on["head"] if on else git("rev-parse", main, cwd=root), "green": None, "timeout_log": "",
             "runs": 0, "red_log": None}
    pinned: dict[str, str] = {}
    if on:
        print(f"ak merge: another gate is testing {', '.join(on.get('tickets') or [])}; gating "
              f"{' '.join(_ticket_of(b) for b in branches)} on top of it", file=sys.stderr)
    conflict_files: dict[str, list[str]] = {}
    red_logs: dict[str, str] = {}
    red_runs: list[tuple[set[str], list[str]]] = []   # (branches of a red run, the tests its log names as failed)
    narrow = cfg_get(cfg, "commands.gate_bisect", "") or ""
    if narrow and not trust.allowed(root, cfg, "commands.gate_bisect"):
        print("ak merge: commands.gate_bisect is not approved (ak trust); bisect halves run the train's gate",
              file=sys.stderr)
        narrow = ""
    timeout = float(cfg_get(cfg, "commands.gate_timeout_min", 60))
    retries = int(cfg_get(cfg, "merge.rebase_retries", 2) or 0)
    def settled() -> None:
        """Stacked: trust a verdict only once the gate below landed exactly what we built on (else Restack)."""
        nonlocal on
        if on:
            try:
                settle(root, main, on, idx=idx)
            except Restack as e:
                raise type(e)(state["runs"])
            on = None

    try:
        def try_set(bs: list[str]) -> tuple[str, list[str]]:
            git("checkout", "--quiet", "--detach", state["base"], cwd=scratch)
            conf = []
            for b in bs:
                r = subprocess.run(["git", "merge", "--no-ff", "--quiet", "--no-edit", "-m",
                                    f"merge {_ticket_of(b)} (ak train)", b],
                                   cwd=scratch, capture_output=True, text=True)
                if r.returncode:
                    conflict_files[b] = conflicted_files(scratch) or conflict_files.get(b, [])
                    subprocess.run(["git", "merge", "--abort"], cwd=scratch, capture_output=True)
                    conf.append(b)
            if len(conf) == len(bs):
                settled()
                return "green", conf
            label = "-".join(_ticket_of(b) for b in bs if b not in conf)[:60]
            log = logs / f"gate-train-{label}-{stamp}.log"
            ok = [b for b in bs if b not in conf]
            t = tier if set(ok) == set(branches) else tier_of(ok)[0]
            cmd = tier_command(cfg, t, sorted({f for b in ok for f in kept[b]}), scratch)
            above = [r for r in red_runs if set(ok) < r[0]]   # a bisect half: the smallest red run holding it
            if narrow and above:
                parent, failed = min(above, key=lambda r: len(r[0]))
                names = bisect_files(failed, sorted({f for b in ok for f in kept[b]}), scratch,
                                     {f for b in parent - set(ok) for f in kept[b]}) if failed else []
                if names:   # none: the log named no failed test, or none is left to run here; the tier runs
                    cmd = narrow.replace("{files}", " ".join(shlex.quote(f) for f in names))
            published = git("rev-parse", "HEAD", cwd=scratch)
            if ours is not None:
                ours.add(published)
            publish_candidate(root, idx, state["base"], published,
                              [_ticket_of(b) for b in bs if b not in conf], on=on, red=bool(red_runs),
                              restacks=restacks)
            rc, tail = gate_run(cfg, root, cmd, scratch, timeout, log, base=state["base"])
            state["runs"] += 1
            settled()
            if rc == 0:
                state["green"] = git("rev-parse", "HEAD", cwd=scratch)
                return "green", conf
            if timed_out(rc, tail):
                state["timeout_log"] = str(log)
                return "timeout", conf
            ts = [_ticket_of(b) for b in bs if b not in conf]
            flaky = rerun_failed(cfg, root, scratch, log, logs / f"gate-rerun-{label}-{stamp}", timeout)
            if flaky:
                record_flake(root, flaky, ts, log)
                state["green"] = git("rev-parse", "HEAD", cwd=scratch)
                return "green", conf
            head = git("rev-parse", "HEAD", cwd=scratch)
            if not red_runs:   # the train's first red: is main itself red on it?
                rlog = logs / f"gate-mainrerun-{label}-{stamp}.log"
                bad = (main_red_tests(cfg, root, scratch, state["base"], log, rlog, timeout) if len(ts) > 1 else
                       all_main_red(cfg, root, scratch, state["base"], log, rlog, timeout))   # one ticket
                if bad:
                    raise main_red(root, main, state["base"], bad, ts, log,
                                   f"the train {', '.join(ts)} is not bisected or blamed; it waits for a fix to "
                                   f"land on {main}, then gates again whole", state["runs"])
            red_logs.update({b: str(log) for b in bs if b not in conf})
            state["red_log"] = log
            publish_candidate(root, idx, state["base"], head, ts, on=on, red=True, restacks=restacks)
            try:
                red_runs.append((set(ok), failed_test_names(log.read_text(errors="replace"))))
            except OSError:
                red_runs.append((set(ok), []))
            return "red", conf

        def build(bs: list[str]) -> bool:
            """main (the train's base) + bs in the scratch tree; False on a conflict."""
            git("checkout", "--quiet", "--detach", state["base"], cwd=scratch)
            for b in bs:
                r = subprocess.run(["git", "merge", "--no-ff", "--quiet", "--no-edit", "-m",
                                    f"merge {_ticket_of(b)} (ak train)", b],
                                   cwd=scratch, capture_output=True, text=True)
                if r.returncode:
                    subprocess.run(["git", "merge", "--abort"], cwd=scratch, capture_output=True)
                    return False
            return True

        def pin(bs: list[str]) -> tuple[str | None, int]:
            """The full run's failed tests only, on main + bs minus one branch: the first such tree they pass
            on names the suspect, and they must fail on main + the suspect alone too. Then the rest lands on that
            evidence (every other test passed on the whole set's tree) without another full run."""
            log, n = state["red_log"], 0
            try:
                text = log.read_text(errors="replace") if log else ""
            except OSError:
                text = ""
            tests = failed_tests(text)
            if set(failed_test_names(text)) - set(tests):   # a failure it cannot re-run alone (collection error)
                return None, 0
            if not (0 < len(tests) <= FLAKE_MAX_TESTS and rerun_command(cfg, tests) and rerun_allowed(root, cfg)):
                return None, 0

            def run(sub: list[str], tag: str) -> int | None:
                """0 = the failed tests pass on main + sub, else their rc; None = timed out. A test whose file only
                a left-out branch adds is not in this tree, so it is not run."""
                nonlocal n
                gone = {f for b in bs if b not in sub for f in kept[b]}
                names = [t for t in tests if t.split("::", 1)[0] not in gone]
                if not names:
                    return 0
                plog = logs / f"gate-pin-{tag}-{stamp}.log"
                rc, tail = gate_run(cfg, root, rerun_command(cfg, names), scratch, timeout, plog)
                n += 1
                state["runs"] += 1
                return None if timed_out(rc, tail) else rc

            for s in bs:
                rest = [b for b in bs if b != s]
                if not build(rest):
                    continue
                rc = run(rest, f"without-{_ticket_of(s)}")
                if rc is None:
                    return None, n
                if rc:
                    continue
                head = git("rev-parse", "HEAD", cwd=scratch)
                if not build([s]) or run([s], f"only-{_ticket_of(s)}") in (None, 0):
                    return None, n
                ts, rt = _ticket_of(s), [_ticket_of(b) for b in rest]
                print(f"ak merge: {', '.join(tests)} fail on {main} + {ts} and pass on {main} + {', '.join(rt)}: "
                      f"landing {', '.join(rt)} without another full run; {ts} fails", file=sys.stderr)
                log_event(root, "gate_pinned", suspect=ts, tests=tests, landed=rt, log=str(log), gate_runs=n)
                pinned[s] = (f"ak merge: gate red in a train on {', '.join(tests)}, which fail on {main} + {ts} "
                             f"and pass on {main} + {', '.join(rt)} (those landed); fix and merge again")
                state["green"] = head
                return s, n
            return None, n

        def merge_moved(new: str, cur: str) -> bool:
            """The green tree `new` with main's `cur` merged into it, in scratch; False = they conflict."""
            git("checkout", "--quiet", "--detach", new, cwd=scratch)
            r = subprocess.run(["git", "merge", "--no-ff", "--quiet", "--no-edit", "-m",
                                "merge main moved meanwhile (ak train)", cur], cwd=scratch, capture_output=True)
            if r.returncode:
                subprocess.run(["git", "merge", "--abort"], cwd=scratch, capture_output=True)
            return not r.returncode

        def commit() -> None:
            deltas = 0
            while True:
                with land_lock(root):
                    new, cur = state["green"], git("rev-parse", main, cwd=root)
                    # a merge landed meanwhile on fast-lane paths or on none of the train's: the green run holds
                    if fast_lane_moved(root, state["base"], cur, diff_paths(root, state["base"], new)):
                        log_event(root, "main_moved_apart", base=state["base"], main=cur)
                        merge_moved(new, cur)
                        state["base"], new = cur, git("rev-parse", "HEAD", cwd=scratch)
                    # cur == new: the gate itself landed the green tree (a project's own merge script)
                    if cur in (state["base"], new) or deltas >= retries or not merge_moved(new, cur):
                        advance_main(root, main, new, state["base"])   # main moved and no delta: GitError
                        ownerstate.record_main(root, new)
                        record_gated(root, state["base"], new)
                        state["base"] = new
                        return
                # main moved by commits touching the train's files: on the green tree with them merged
                # in, run only the tests of what landed, outside the land lock, then land that
                cmd, dwhy = delta_command(root, cfg, scratch, state["base"], cur)
                if not cmd:
                    raise GitError(f"{main} moved during the gate ({state['base'][:9]} -> {cur[:9]}) and only a "
                                   f"full gate could check it ({dwhy}); run ak merge again")
                deltas += 1
                print(f"ak merge: {dwhy}", file=sys.stderr)
                log_event(root, "delta_gate", tickets=[_ticket_of(b) for b in branches], base=state["base"],
                          main=cur, cmd=cmd)
                dlog = logs / f"gate-delta-{_ticket_of(branches[0])}-{stamp}-{deltas}.log"
                rc, tail = gate_run(cfg, root, cmd, scratch, timeout, dlog, base=cur)
                state["runs"] += 1
                if rc:
                    raise GitError(f"{main} moved during the gate ({state['base'][:9]} -> {cur[:9]}) and the tests "
                                   f"of what landed fail on the train merged with it ({rc}), log {dlog}:\n{tail}")
                state["base"], state["green"] = cur, git("rev-parse", "HEAD", cwd=scratch)

        why = main_problem(root)
        if why or (not on and git("rev-parse", main, cwd=root) != state["base"]):
            return why or f"{main} moved"
        stacked_on = list(on.get("tickets") or []) if on else []
        timed: list[str] = []
        merged, failed, conflicts, runs = land_train(
            branches, try_set=try_set, commit=commit, bisect=bool(cfg_get(cfg, "merge.bisect", True)),
            timed_out=timed, pin=pin)
    except GitError as e:
        return str(e)
    finally:
        clear_candidate(root, idx)
        git("worktree", "remove", "--force", str(scratch), cwd=root, check=False)
    return {"merged": merged, "failed": failed, "conflicts": conflicts, "timed_out": timed, "runs": runs,
            "conflict_files": conflict_files, "red_logs": red_logs, "timeout_log": state["timeout_log"],
            "timeout_min": timeout, "tier": tier, "stacked_on": stacked_on,
            "pinned": {_ticket_of(b): t for b, t in pinned.items()}}


def merge_train(root: Path, tickets: list[str], **kw) -> Result:
    """Land several tickets in one gate (see _merge_train); the outcome always goes to the results log."""
    who = "train " + " ".join(tickets)
    try:
        res = _merge_train(root, tickets, **kw)
    except BaseException as e:
        record_result(root, who, None, f"{type(e).__name__}: {e}")
        raise
    record_result(root, who, res)
    return res


def _merge_train(root: Path, tickets: list[str], *, cfg: dict | None = None, pre_gate: bool = True,
                 wait_max: float | None = None) -> Result:
    cfg = cfg if cfg is not None else load_config(root)
    main = cfg_get(cfg, "project.main_branch", "main")
    gate = cfg_get(cfg, "commands.gate", "") or ""
    if not gate:
        return Result(CANNOT, "no gate configured (commands.gate)")
    if not trust.allowed(root, cfg, "commands.gate"):
        return Result(CANNOT, trust.refusal("commands.gate"))
    if cfg_get(cfg, "merge.mode", "local") == "pr":
        return Result(CANNOT, "merge.mode = pr opens one PR per ticket: run ak merge --ticket T-n for each")
    cap = int(cfg_get(cfg, "merge.train_max", 8) or 8)
    if len(tickets) > cap:
        return Result(CANNOT, f"train of {len(tickets)} is over merge.train_max={cap}")
    branches = [ticket_branch(t) for t in tickets]
    held = [t for t, b in zip(tickets, branches) if is_frozen(root, b)]
    if held:
        return Result(FROZEN, f"merges are frozen: {is_frozen(root)} (not on the allow-list: {' '.join(held)})")
    for b in branches:
        if subprocess.run(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{b}"], cwd=root).returncode:
            return Result(CANNOT, f"no branch {b}")
    for t, b in zip(tickets, branches):
        why = owner_problem(root, t, main, git("rev-parse", b, cwd=root))
        if why:
            return Result(CANNOT, why)
    why = main_problem(root) or _dirty_before_gate(root, main, [git("rev-parse", b, cwd=root) for b in branches])
    if why:
        return Result(CANNOT, why)
    logs = state_dir(root) / "logs"
    stamp = time.strftime("%Y%m%d-%H%M%S")

    pre_failed: list[str] = []
    pg = cfg_get(cfg, "commands.pre_gate", "") or ""
    if pre_gate and pg:
        from agentrykit.worktree import find_for_ticket
        for t, b in zip(tickets, branches):
            w = find_for_ticket(root, b)
            if not w:
                continue  # no worktree: the train gate will judge it
            files = changed_files(Path(w["path"]), main)
            cmd = pg.replace("{files}", " ".join(shlex.quote(f) for f in files))
            rc, _ = pre_gate_run(root, cfg, _ticket_of(b), cmd, Path(w["path"]),
                                 logs / f"pregate-{_ticket_of(b)}-{stamp}.log")
            if rc:
                pre_failed.append(b)
                log_event(root, "pre_gate_failed", ticket=_ticket_of(b), rc=rc)
        branches = [b for b in branches if b not in pre_failed]

    pre_merge_hook(root, cfg, root, " ".join(tickets), " ".join(branches), logs, stamp)
    waited = 0
    while True:
        try:
            with slots.acquire(root, "gate", cfg, label=f"train {' '.join(tickets)}", wait_max=wait_max) as idx:
                out = _run_train(root, cfg, branches, logs, stamp, idx)
            break
        except MainRed as e:      # out of the slot, so the fix gates meanwhile
            waited += e.runs
            wait_main_fix(root, main, e)
    if isinstance(out, str):
        return Result(CANNOT, out)
    merged, failed, conflicts, timed, runs = out["merged"], out["failed"], out["conflicts"], out["timed_out"], \
        out["runs"] + waited
    conflict_files = out["conflict_files"]
    failed = pre_failed + failed
    mt, ft, ct, tt = ([_ticket_of(b) for b in xs] for xs in (merged, failed, conflicts, timed))
    head = git("rev-parse", main, cwd=root)
    if mt:
        log_event(root, "merged", tickets=mt, head=head, gate_runs=runs, train=True, gate_tier=out["tier"])
        maincheck.kick(root, cfg)
    if ft:
        log_event(root, "gate_failed", tickets=ft, gate_runs=runs, train=True)
    if tt:
        log_event(root, "gate_timeout", tickets=tt, gate_runs=runs, train=True, log=out["timeout_log"],
                  load=round(os.getloadavg()[0], 1))
    for b in conflicts:
        log_event(root, "conflict", ticket=_ticket_of(b), files=conflict_files.get(b, []), train=True)
    for t in mt:
        board_note(root, t, f"ak merge: merged in a train -> {main} @ {head[:9]}")
    for t in ft:
        board_note(root, t, out.get("pinned", {}).get(t)
                   or "ak merge: gate red in a train (isolated by bisect); fix and merge again")
    tmsg = timeout_message(out["timeout_min"], Path(out["timeout_log"])) if tt else ""
    for t in tt:
        board_note(root, t, "ak merge: " + tmsg)
    for b in conflicts:
        back_to_worker(root, _ticket_of(b), main, conflict_files.get(b) or ["(see git merge)"])
    code = OK if mt and not ft and not ct and not tt else (RED if ft else TIMEOUT if tt else CONFLICT if ct else OK)
    conf_txt = "; ".join(f"{_ticket_of(b)} in {', '.join(conflict_files.get(b, []))}" for b in conflicts)
    msg = (f"train: merged {', '.join(mt) or 'none'}; red {', '.join(ft) or 'none'}; "
           f"conflicts {conf_txt or 'none'}; "
           + (f"timed out {', '.join(tt)}; " if tt else "")
           + f"{runs} gate run(s)" + (f"\n{tmsg}" if tt else ""))
    return Result(code, msg, merged=mt, failed=ft, conflicts=ct, gate_runs=runs, head=head)


# ---------------------------------------------------------------- a second gate on top of the first
# Each gate publishes the commit it tests (its candidate) by slot. A gate that starts while another gate of this
# project tests a candidate builds on top of that commit instead of main, and trusts its own verdict only once the
# other gate has settled: main now at that candidate = it landed exactly what was under us; anything else (red,
# bisected, timed out, main moved by hand) = gate again, on the real main or on the next candidate. A train that has
# gone red marks its candidates red: no gate stacks on them or starts beside them, it waits for that train.

class Restack(Exception):
    """The gate this one was stacked on did not land the commit it was testing."""


class StackCycle(Restack):
    """The gate this one waits on waits, through the stacked-on records, on this one: gate again alone."""


def _cand_dir(root: Path) -> Path:
    return state_dir(root) / "slots" / "gate" / "candidate"


def publish_candidate(root: Path, idx: int | None, base: str, head: str, tickets: list[str],
                      on: dict | None = None, red: bool = False, restacks: int = 0) -> None:
    if idx is None:
        return
    d = _cand_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".{idx}.tmp"
    tmp.write_text(json.dumps({"slot": idx, "pid": os.getpid(), "base": base, "head": head, "tickets": tickets,
                               "on": on["slot"] if on else None, "red": red, "ts": time.time(),
                               "restacks": restacks}))
    os.replace(tmp, d / f"{idx}.json")


def clear_candidate(root: Path, idx: int | None) -> None:
    if idx is not None:
        (_cand_dir(root) / f"{idx}.json").unlink(missing_ok=True)


def candidates(root: Path) -> list[dict]:
    """The live gates' candidates, oldest first (a dead holder's is ignored)."""
    out = []
    for f in _cand_dir(root).glob("*.json"):
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if slots._pid_alive(int(d.get("pid", 0) or 0)):
            out.append(d)
    return sorted(out, key=lambda d: d.get("ts", 0))


def _others(root: Path, idx: int, ours: set[str] = frozenset()) -> list[dict]:
    """The candidates of the other gates, less any stacked on ours: "on" names a slot, and slots are reused,
    so a candidate is on us only while it is built on the candidate our slot tests now. Once the gate it was
    stacked on has left that slot, it gates on main like any other, and a new gate there stacks on it.
    `ours`, the heads this gate published before (its candidate is cleared between tries): one built on
    any of them is still on us, and it waits for us to land, so stacking on it would have each wait on the other."""
    cs = candidates(root)
    mine = {c.get("head") for c in cs if c.get("slot") == idx} | set(ours)
    return [c for c in cs if c.get("slot") != idx and not (c.get("on") == idx and c.get("base") in mine)]


def stack_candidate(root: Path, idx: int | None, ours: set[str] = frozenset()) -> dict | None:
    """The newest candidate another gate slot of this project is testing (None for the first gate); `ours`: see
    _others."""
    if idx is None:
        return None
    others = _others(root, idx, ours)
    return others[-1] if others else None


def wait_red(root: Path, idx: int | None, ours: set[str] = frozenset(), *, poll: float = 0.25) -> None:
    """Wait while another gate (not one stacked on us) tests a train that has gone red: its bisect lands
    commits a gate stacked on or beside it was not tested with, so it is rebuilt once that train is done.
    `ours`: see _others; a red gate built on a head we published before is on us, not waited for."""
    told = False
    while idx is not None:
        red = [c for c in _others(root, idx, ours) if c.get("red")]
        if not red:
            return
        if not told:
            print(f"ak merge: {', '.join(red[0].get('tickets') or ['another gate'])} went red and is bisecting; "
                  "waiting for it to finish before gating", file=sys.stderr)
            told = True
        time.sleep(poll)


def wait_cycle(root: Path, idx: int | None, on: dict) -> list[dict]:
    """The gates on a wait cycle through `on`, or []. A gate waits on the slot its candidate is "on" while
    that slot's live candidate is still the head it was built on (settle); follow those waits from `on`: back at
    our own slot (or at a gate seen before) means the gate we wait on, through the chain, waits on us."""
    if idx is None:
        return []
    by_slot = {c.get("slot"): c for c in candidates(root)}
    chain, seen, cur = [], {idx}, by_slot.get(on["slot"])
    if not cur or cur.get("head") != on["head"]:
        return []
    while True:
        chain.append(cur)
        seen.add(cur.get("slot"))
        nxt = by_slot.get(cur.get("on"))
        if not nxt or nxt.get("head") != cur.get("base"):
            return []
        if nxt.get("slot") in seen:
            return chain
        cur = nxt


def settle(root: Path, main: str, on: dict, *, poll: float = 0.25, idx: int | None = None) -> None:
    """Wait until the gate we are stacked on is done with `on` (its candidate changed, cleared, or its holder
    died); raise Restack unless main is now exactly that candidate. Raise StackCycle, not wait, once that gate
    waits on us through the stacked-on records: neither could ever land."""
    f = _cand_dir(root) / f"{on['slot']}.json"
    told = False
    while True:
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            break
        if d.get("head") != on["head"] or not slots._pid_alive(int(d.get("pid", 0) or 0)):
            break
        cycle = wait_cycle(root, idx, on)
        if cycle:
            ts = [t for c in cycle for t in c.get("tickets") or []]
            print(f"ak merge: {', '.join(ts) or 'the other gate'} waits on this gate too (a stacking cycle); "
                  "gating alone on main", file=sys.stderr)
            log_event(root, "stack_cycle", slot=idx, on=[c.get("slot") for c in cycle], tickets=ts)
            raise StackCycle()
        if not told:
            print(f"ak merge: waiting for {', '.join(on.get('tickets') or ['the other gate'])} to land first "
                  "(this gate tested on top of it)", file=sys.stderr)
            told = True
        time.sleep(poll)
    with land_lock(root):
        if git("rev-parse", main, cwd=root) != on["head"]:
            raise Restack()


# ---------------------------------------------------------------- batch: queued merges through one gate

def batching(cfg: dict) -> bool:
    """merge.batch on and room for more than one ticket. Any number of gate slots: claims are made under
    the slots' pick lock, where a waiter also takes its slot, so a claimed waiter never starts its own gate."""
    return bool(cfg_get(cfg, "merge.batch", True)) and _batch_max(cfg) != 1


def _batch_max(cfg: dict) -> int:
    """merge.batch_max: 0 (the default) = no cap, every queued waiter."""
    return max(0, int(cfg_get(cfg, "merge.batch_max", 0) or 0))


def _batch_dir(root: Path) -> Path:
    return state_dir(root) / "slots" / "gate" / "batch"


def batch_handoff(root: Path, ticket: str):
    """A queued `ak merge`'s look at its ticket: None (nothing, wait as usual), slots.WAIT (a live batch is testing
    it) or the batch's result for it (a dict: code, message, head)."""
    f = _batch_dir(root) / f"{ticket}.json"
    try:
        d = json.loads(f.read_text())
    except (OSError, ValueError):
        return None
    if "result" in d:
        f.unlink(missing_ok=True)
        return None if d["result"].get("retry") else d["result"]
    if slots._pid_alive(int(d.get("pid", 0) or 0)):
        return slots.WAIT
    f.unlink(missing_ok=True)       # its batch died before a result: this merge goes on by itself
    return None


def claim_batch(root: Path, cfg: dict, ticket: str) -> list[dict]:
    """The slot holder takes the `ak merge` waiters queued behind it, in queue order (all of them, or up to
    merge.batch_max tickets in all when that is set): only those whose branch is still at the commit their own checks passed and that a freeze does not hold."""
    cap = _batch_max(cfg)
    room = cap - 1 if cap else None
    main = cfg_get(cfg, "project.main_branch", "main")
    d = _batch_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    cool = timed_out_lately(root, cfg)
    with slots._picking(root):
        return _claim(root, ticket, room, main, d, cool)


def timed_out_lately(root: Path, cfg: dict) -> set[str]:
    """Tickets a gate timed out on within `merge.timeout_cooloff_min`: no batch takes them, and their own
    merge gates them alone, so a hang suspect never rides with other tickets again at once."""
    mins = float(cfg_get(cfg, "merge.timeout_cooloff_min", 30) or 0)
    if mins <= 0:
        return set()
    since = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(minutes=mins)
    return {t for e in read_events(root, since) if e.get("kind") == "gate_timeout" for t in e.get("tickets") or []}


def _claim(root: Path, ticket: str, room: int | None, main: str, d: Path,
           cool: set[str] = frozenset()) -> list[dict]:
    out: list[dict] = []
    for e in slots.queued(root, "gate"):
        b = e.get("batch") or {}
        t, br = b.get("ticket"), b.get("branch") or ticket_branch(str(b.get("ticket")))
        if room is not None and len(out) >= room:
            break
        if not t or t == ticket or t in cool or any(c["ticket"] == t for c in out) or is_frozen(root, br):
            continue
        if git("rev-parse", "--verify", "--quiet", f"refs/heads/{br}", cwd=root, check=False) != b.get("tip") \
                or _is_ancestor(root, str(b.get("tip")), main):     # moved since its checks, or nothing to land
            continue
        f = d / f"{t}.json"
        if f.exists() and batch_handoff(root, t) is slots.WAIT:
            continue
        try:
            fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w") as fh:
            json.dump({"by": ticket, "pid": os.getpid()}, fh)
        out.append({"ticket": t, "branch": br})
    return out


def _finish_claim(root: Path, ticket: str, result: dict) -> None:
    f = _batch_dir(root) / f"{ticket}.json"
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps({"by": "", "pid": 0, "result": result}))
    os.replace(tmp, f)


def batch_result(root: Path, ticket: str, r: dict) -> Result:
    code = int(r.get("code", CANNOT))
    return _report(root, ticket, Result(code, str(r.get("message", "")), merged=[ticket] if code == OK else [],
                                        failed=[ticket] if code == RED else [], head=str(r.get("head", ""))))


def _merge_batch(root: Path, cfg: dict, ticket: str, branch: str, claims: list[dict], logs: Path,
                 stamp: str, idx: int | None = None) -> Result:
    """Gate `ticket` with the queued tickets it claimed as one train (bisect on red), under the slot it holds.
    Each claimed waiter gets its own outcome; one that conflicts goes back to its queue (`retry`), because the
    conflict may be with another ticket of the batch that did not land."""
    main = cfg_get(cfg, "project.main_branch", "main")
    others = [c["ticket"] for c in claims]
    tick_of = {branch: ticket, **{c["branch"]: c["ticket"] for c in claims}}
    if others:
        print(f"ak merge: {ticket} goes through the gate together with {', '.join(others)}, queued behind it "
              "(merge.batch)", file=sys.stderr)
        log_event(root, "merge_batch", tickets=[ticket] + others)
    try:
        out = _run_train(root, cfg, list(tick_of), logs, stamp, idx)
    except MainRed as e:      # each waiter leaves the queue and waits for the fix, as this merge does
        for t in others:
            _finish_claim(root, t, {"main_red": e.sha, "tests": e.tests, "tickets": e.tickets})
        raise
    except BaseException:
        for t in others:
            _finish_claim(root, t, {"retry": True})
        raise
    if isinstance(out, str):
        for t in others:
            _finish_claim(root, t, {"retry": True})
        return _report(root, ticket, Result(CANNOT, out))
    head, runs = git("rev-parse", main, cwd=root), out["runs"]
    mt = [tick_of[b] for b in out["merged"]]
    tt = [tick_of[b] for b in out["timed_out"]]
    if mt:
        log_event(root, "merged", tickets=mt, head=head, gate_runs=runs, batch=True, gate_tier=out["tier"])
        maincheck.kick(root, cfg)
    for b in out["failed"]:
        log_event(root, "gate_failed", tickets=[tick_of[b]], gate_runs=runs, batch=True, log=out["red_logs"].get(b, ""))
    if tt:
        log_event(root, "gate_timeout", tickets=tt, gate_runs=runs, batch=True, log=out["timeout_log"],
                  load=round(os.getloadavg()[0], 1))
    tmsg = timeout_message(out["timeout_min"], Path(out["timeout_log"])) if tt else ""

    below = f"gated on top of {', '.join(out['stacked_on'])}" if out.get("stacked_on") else ""

    def outcome(b: str) -> dict:
        """Its mates are the batch's other tickets that landed (merged) or that rode with it (failed)."""
        t = tick_of[b]
        if b in out["merged"]:
            mates = ", ".join(tick_of[x] for x in out["merged"] if x != b)
            how = "; ".join(x for x in (f"landed in a batch with {mates}" if mates else "", below,
                                        f"{runs} gate run(s)") if x)
            return {"code": OK, "head": head, "message": f"merged {t} -> {main} @ {head[:9]} ({how})"}
        if b in out["failed"]:
            mates = ", ".join(x for x in tick_of.values() if x != t)
            return {"code": RED, "message": f"gate failed in a batch with {mates or 'no other ticket'} (bisect "
                                            f"isolated {t}), log {out['red_logs'].get(b, '')}"}
        if b in out["timed_out"]:
            return {"code": TIMEOUT, "message": tmsg}
        return {"retry": True}
    for c in claims:
        _finish_claim(root, c["ticket"], outcome(c["branch"]))
    if branch in out["conflicts"]:
        files = out["conflict_files"].get(branch) or ["(see git merge)"]
        log_event(root, "conflict", ticket=ticket, files=files, batch=True)
        back_to_worker(root, ticket, main, files)
        return Result(CONFLICT, conflict_message(main, files), conflicts=[ticket], gate_runs=runs)
    r = outcome(branch)
    res = Result(r["code"], r["message"], merged=[ticket] if r["code"] == OK else [],
                 failed=[ticket] if r["code"] == RED else [], gate_runs=runs, head=r.get("head", ""))
    return _report(root, ticket, res)


# ---------------------------------------------------------------- CLI

def ticket_worktree(root: Path, ticket: str) -> Path | None:
    """The ticket's worktree. When its worker is gone and the worktree with it, it is made again from the
    ticket's branch, as `ak wt new` does. None when there is no branch either."""
    from agentrykit import worktree as W
    w = W.find_for_ticket(root, ticket)
    if w and Path(w["path"]).is_dir():
        return Path(w["path"])
    br = ticket_branch(ticket)
    if subprocess.run(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{br}"], cwd=root).returncode:
        return None
    if w:   # registered but its folder is gone: git would refuse to add it again
        git("worktree", "prune", cwd=root)
    path = W.new_worktree(root, ticket)
    print(f"ak merge: {ticket} had no worktree; made it again from {br} at {path}", file=sys.stderr)
    return path


def landed_by_other(root: Path, ticket: str) -> None:
    """Someone other than the ticket's worker (the top chat, the lead, the owner) landed it: the ticket is done
    and its still-open worker chat is closed. The worker's own merge is left alone: it sets review and
    retires itself."""
    if os.environ.get("AGENTRYKIT_TICKET", "") == ticket:
        return
    from agentrykit import board as B
    try:
        b = B.board_for(root)
        if b.get(ticket)["status"] != "done":
            b.update(ticket, status="done", by="ak merge", by_owner=B.owner_session(),
                     note="landed by someone other than its worker")
    except Exception:  # noqa: BLE001 - no such ticket on the board (or held): the merge stands
        pass
    try:
        B._stop_chat(ticket, f"{ticket} was merged by {B.me()}; its chat is closed")
    except Exception as e:  # noqa: BLE001 - the merge stands; reap closes the chat on its next pass
        print(f"its chat was not stopped ({e}); reap closes it on its next pass", file=sys.stderr)


def red_gate_log(root: Path, ticket: str | None = None) -> Path | None:
    """The log of the newest red gate (of `ticket`, if named), from the gate_failed event that names it.
    Never "the newest gate log": that is often the retry still running."""
    for ev in reversed(read_events(root)):
        if ev.get("kind") == "gate_failed" and ev.get("log") and (not ticket or ticket in (ev.get("tickets") or [])):
            return Path(ev["log"])
    return None


def failure_summary(text: str, lines: int = 40) -> str:
    """pytest's FAILURES section on (capped at `lines` from the end), else the log's last `lines` lines."""
    rows = text.splitlines()
    start = next((i for i, r in enumerate(rows) if r.startswith("=") and " FAILURES " in r), 0)
    return "\n".join(rows[start:][-lines:])


def _cmd_log(a) -> int:
    root = repo_root()
    log = red_gate_log(root, a.ticket)
    if log is None:
        print("ak merge --log: no red gate on record" + (f" for {a.ticket}" if a.ticket else ""), file=sys.stderr)
        return CANNOT
    try:
        text = log.read_text(errors="replace")
    except OSError as e:
        print(f"ak merge --log: {log}: {e.strerror or e}", file=sys.stderr)
        return CANNOT
    print(f"{log}\n{failure_summary(text)}")
    return OK


def _cmd_slim_tests(a) -> int:
    """`ak merge --slim-tests BASE`: for a gate script that picks its own tests, the test files that name
    or import what BASE...HEAD changed here (naming_tests), one per line."""
    cwd, cfg = Path.cwd(), load_config(repo_root())
    dirs = a.test_dir or cfg_get(cfg, "merge.slim_test_dirs", []) or []
    if not dirs:
        print("ak merge --slim-tests: name the test folders (--test-dir, or merge.slim_test_dirs)", file=sys.stderr)
        return CANNOT
    try:
        kept = kept_names(cwd, a.slim_tests, "HEAD")
    except GitError as e:
        print(f"ak merge --slim-tests: {e}", file=sys.stderr)
        return CANNOT
    for f in naming_tests(cfg, cwd, kept, dirs):
        print(f)
    return OK


def _cmd_merge(a) -> int:
    if getattr(a, "log", False) is True:
        return _cmd_log(a)
    if isinstance(getattr(a, "slim_tests", None), str):
        return _cmd_slim_tests(a)
    from agentrykit import akd
    if akd.agent_side():           # strict tier, a chat: a request to akd; the gate runs as ak-gate
        if a.accept_main or a.train or getattr(a, "sync_remote", False) is True:
            from agentrykit import owner
            why = owner.refusal("ak merge --accept-main/--train/--sync-remote") or \
                "they are the owner's, in their own terminal"
            print(f"ak merge: {why}", file=sys.stderr)
            return CANNOT
        from agentrykit.board import BoardError
        try:
            return akd.client_merge(a.ticket)
        except BoardError as e:
            print(f"ak merge: {e}", file=sys.stderr)
            return CANNOT
    try:
        root = repo_root()
        if a.accept_main:
            print(accept_main(root, reason=getattr(a, "reason", "") or ""))
            return OK
        if getattr(a, "sync_remote", False) is True:
            print(sync_remote(root))
            return OK
        from agentrykit import worktree as W
        if W.strict_clones() and not a.train:
            if not a.ticket:
                print("ak merge: name the ticket (--ticket T-n); in the strict tier its work is in a clone",
                      file=sys.stderr)
                return CANNOT
            from agentrykit import owner, strict_merge
            res = strict_merge.land(root, a.ticket, chat=owner.in_chat(), priority=a.priority, wait_max=a.wait_max)
            print(res.message, file=sys.stdout if res.code == OK else sys.stderr)
            return res.code
        if getattr(a, "parked_run", False) is True:
            return _parked_run(root, a.ticket, getattr(a, "note", "") or "", not a.no_pre_gate)
        if a.train:
            res = merge_train(root, a.train, pre_gate=not a.no_pre_gate, wait_max=a.wait_max)
        else:
            if a.ticket:
                wt = ticket_worktree(root, a.ticket)
                if not wt:
                    print(f"ak merge: no worktree or branch for {a.ticket} (ak wt new {a.ticket})", file=sys.stderr)
                    return CANNOT
            else:
                wt = toplevel()
            tk = _ticket_of(git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt))
            park = ((lambda: park_merge(root, wt, tk, getattr(a, "note", "") or ""))
                    if getattr(a, "park", False) is True else None)
            res = merge_one(root, wt, pre_gate=not a.no_pre_gate, priority=a.priority, wait_max=a.wait_max,
                            park=park)
            if res.code == OK and not res.pr_url:
                landed_by_other(root, _ticket_of(git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt)))
    except slots.NoSlot as e:
        print(f"ak merge: {e}", file=sys.stderr)
        return CANNOT
    except GitError as e:
        print(f"ak merge: {e}", file=sys.stderr)
        return CANNOT
    print(res.message, file=sys.stdout if res.code == OK else sys.stderr)
    return res.code


def _cmd_freeze(a) -> int:
    root = repo_root()
    if a.state == "on":
        freeze(root, a.reason, a.allow or ())
        log_event(root, "freeze", reason=a.reason or "", allow=a.allow or [])
        print("merges frozen" + (f"; allowed: {' '.join(frozen_allow(root))}" if frozen_allow(root) else ""))
    elif a.state == "off":
        frozen_file(root).unlink(missing_ok=True)
        log_event(root, "unfreeze")
        print("merges open")
    elif a.state in ("allow", "disallow"):
        if not a.reason:
            print(f"ak freeze {a.state}: name a branch or ticket", file=sys.stderr)
            return 2
        try:
            names = set_allowed(root, a.reason, a.state == "allow")
        except ValueError as e:
            print(f"ak freeze: {e}", file=sys.stderr)
            return 2
        print(f"allowed while frozen: {' '.join(names) or 'none'}")
    else:
        why = is_frozen(root)
        allow = frozen_allow(root)
        print((f"frozen: {why}" + (f"\nallowed: {' '.join(allow)}" if allow else "")) if why else "open")
    return 0


def register(sub) -> None:
    p = sub.add_parser("merge", help="gate and fast-forward a ticket (or a train) onto main, locally")
    p.add_argument("--ticket", help="merge this ticket's worktree (default: the current worktree)")
    p.add_argument("--train", nargs="+", metavar="TICKET", help="gate several tickets together; bisect on red")
    p.add_argument("--accept-main", action="store_true",
                   help="accept main as it is now, after a commit made outside the gate; a forward move only. "
                        "Any chat may: logged with who, the commits and --reason, and listed for the owner")
    p.add_argument("--reason", default="", help="with --accept-main: why (logged; \"(no reason given)\" without it)")
    p.add_argument("--sync-remote", action="store_true",
                   help="fetch merge.remote and fast-forward main to its main, merge commits kept (never a rebase), "
                        "then record it as accepted; refused without change when it is not a fast-forward")
    p.add_argument("--log", action="store_true",
                   help="print the newest red gate's log path and its failures (with --ticket: that ticket's)")
    p.add_argument("--no-pre-gate", action="store_true", help="skip commands.pre_gate")
    p.add_argument("--priority", type=int, default=0,
                   help="gate queue priority: higher goes first, default 0 (a fast-lane merge does not queue)")
    p.add_argument("--wait-max", type=float, default=None,
                   help="give up waiting in the gate queue after N s (queue time only: the gate run itself is "
                        "limited by commands.gate_timeout_min, from when the gate command starts). Use this, never "
                        "a `timeout` around ak merge")
    p.add_argument("--park", action="store_true",
                   help="a chat's last step: when the gate is busy, park the ticket and let the merge wait "
                        "without the chat (exit 7: run `ak retire`); green -> review with --note, red -> requeued "
                        "for a fresh chat. A free gate merges here as usual")
    p.add_argument("--note", default="", help="with --park: the evidence for the review note (commit, tests)")
    p.add_argument("--slim-tests", metavar="BASE",
                   help="print the test files that name or import a file BASE...HEAD changed (under --test-dir or "
                        "merge.slim_test_dirs; merge.slim_test_cap), for a gate script picking its own tests; "
                        "merges nothing")
    p.add_argument("--test-dir", action="append", metavar="DIR", help="with --slim-tests: a test folder (repeat)")
    p.add_argument("--parked-run", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=_cmd_merge)
    p.epilog = ("exit: 0 merged, 1 red, 2 conflict, 3 cannot start, 4 frozen, 6 gate timed out (not red: run ak "
                "merge again later, don't re-run the tests), 7 parked (--park: run `ak retire`)")
    fz = sub.add_parser("freeze", help="stop or reopen merges: on|off|status|allow|disallow")
    fz.add_argument("state", choices=("on", "off", "status", "allow", "disallow"), nargs="?", default="status")
    fz.add_argument("reason", nargs="?", default="", help="the reason (on), or the branch/ticket (allow, disallow)")
    fz.add_argument("--allow", action="append", metavar="BRANCH_OR_TICKET",
                    help="with on: these may still merge (repeat)")
    fz.set_defaults(func=_cmd_freeze)
