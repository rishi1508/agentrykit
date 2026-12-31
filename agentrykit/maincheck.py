"""The main check: after a merge lands, `commands.main_check` (the full suite; empty = off) runs in the
background on the new main, so two tickets that each passed a targeted gate but break a test together are caught.

It runs in its own detached checkout of main's commit (state dir, removed after), at low priority, never in the
gate slot. At most one run at a time: merges that land while it runs are covered by one next run on the newest main.
`commands.main_check_every` = N: a run starts once N merges landed since the last checked commit.
Red: an urgent channel post and a `main_check_red` event naming the commit, the range since the last green check,
the tickets merged in that range and the log, and one board ticket "main check red" (developer, P1); while that
ticket is open, a later red is a note on it, not a second ticket. Green: the commit is recorded as checked. A run
stopped at commands.main_check_timeout_min (0 = commands.gate_timeout_min) is neither: a `main_check_timeout`
event and no post. `ak doctor` shows the last.

Async (`commands.main_check_poll` set; e.g. a CI pipeline of hours): main_check only starts the run and prints
a handle (its last output line) and exits 0; the kit keeps it as `pending` with the commit. The watcher's loop
(poll_once) runs the poll command, {handle} filled in, at most every POLL_EVERY_SEC: exit 0 green, 1 red, 3 still
running, 75 deferred (given up for now, e.g. a release pipeline needs the CI runner: not red, not recorded as
checked; the next trigger tries again), anything else a poll error (logged, retried, never red). Past main_check_timeout_min it is given up as timed
out. While one is pending no other starts; when it ends, one run covers the merges since. A result is only ever
reported for the handle's own commit, so a run that timed out or errored never makes the next one red.

Unchecked: a run that gives no result (deferred, could not start, timed out) leaves main unchecked; the state
keeps the first such commit and time, the merges since the last green/red result and the last reason. Each new reason
is posted once to the top role (not urgent); past 2 x main_check_every merges or ESCALATE_HOURS it is posted once,
urgent. A deferral is retried every RETRY_EVERY_SEC by the watcher, not only at the next merge. A green or red result
clears it. `ak doctor` shows "main unchecked since <time> (<n> merges): <reason>".

Next commit: exit 76 from the start or the poll is a deferral that no retry on this commit can change (e.g. its
pipeline was cancelled and the CI makes no second one for the same commit): nothing starts until main has moved.

No answer: a poll that cannot tell (any other exit code, e.g. the CI server is out of reach) stops the clock:
the time since the last answer does not count towards main_check_timeout_min. After LOST_HOURS without an answer the
run is given up as "no answer", with the poll's last line, never as timed out.

Own commit: an async run may be a pipeline on another commit (e.g. a reused release pipeline at a merge of
main with other work). The start or poll prints `commit: <sha>` for the commit the pipeline ran on; a result then
names the handle and that commit ("red at <its commit> (run <handle>)"), and when it is not main's checked commit it
adds that main's commit itself is unchecked (no run finished on it).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from agentrykit import gatescript, nightly, slots, trust
from agentrykit._ccommon import cfg_get, file_lock, git, load_config, log_event, read_events, state_dir

NICE = 10
POLL_EVERY_SEC = 300
POLL_RUNNING = 3
DEFERRED = 75             # main_check exits 75 (EX_TEMPFAIL) = not started now (e.g. a PROD pipeline
                          # is running): nothing recorded, never red; the next trigger tries again
DEFERRED_NEXT = 76        # deferred, and trying this commit again is no use: wait until main moves
POLL_TIMEOUT_SEC = 300
RETRY_EVERY_SEC = 300     # a deferred start is tried again this often by the watcher
LOST_HOURS = 24           # a run whose poll could not tell for this long is given up
ESCALATE_HOURS = 12       # main unchecked this long (or 2 x main_check_every merges) is posted urgent


def _file(root: Path) -> Path:
    return state_dir(root) / "main-check.json"


def state(root: Path) -> dict:
    try:
        return json.loads(_file(root).read_text())
    except (OSError, ValueError):
        return {}


def _save(root: Path, d: dict) -> None:
    f = _file(root)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1))
    os.replace(tmp, f)


def command(root: Path, cfg: dict) -> str:
    key = "commands.main_check"
    if not cfg_get(cfg, key, "") and nightly.hours() and cfg_get(cfg, "commands.gate_slim", ""):
        key = "commands.gate"       # merges run the slim gate, so the full one is the night's run
    cmd = str(cfg_get(cfg, key, "") or "")
    return cmd if cmd and trust.allowed(root, cfg, key) else ""


def poll_command(root: Path, cfg: dict) -> str:
    cmd = str(cfg_get(cfg, "commands.main_check_poll", "") or "")
    return cmd if cmd and trust.allowed(root, cfg, "commands.main_check_poll") else ""


def timeout_min(cfg: dict) -> float:
    return float(cfg_get(cfg, "commands.main_check_timeout_min", 0) or cfg_get(cfg, "commands.gate_timeout_min", 60))


def pending(root: Path, cfg: dict) -> dict:
    """The async run waiting for its result ({} when none, or when async mode is off)."""
    return (state(root).get("pending") or {}) if poll_command(root, cfg) else {}


def _lock(root: Path) -> Path:
    return state_dir(root) / "main-check.lock"


def busy(root: Path) -> bool:
    try:
        with file_lock(_lock(root), blocking=False):
            return False
    except BlockingIOError:
        return True


def kick(root: Path, cfg: dict) -> None:
    """After a merge landed: start the check in the background, unless it is off. Never fails the merge."""
    try:
        if command(root, cfg) and due(root, cfg):
            start(root, cfg)
    except Exception as e:  # noqa: BLE001 - the merge stands; the next merge starts it again
        log_event(root, "main_check_error", error=f"{type(e).__name__}: {e}"[:300])


def start(root: Path, cfg: dict | None = None) -> None:
    """A detached runner. A run already going checks the newest main again when it ends, so none is started."""
    if busy(root):
        return
    out = state_dir(root) / "logs" / "main-check.out"
    out.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent.parent))
    with out.open("a") as fh:
        subprocess.Popen([sys.executable, "-m", "agentrykit.maincheck", str(root)], cwd=root, env=env,
                         stdin=subprocess.DEVNULL, stdout=fh, stderr=fh, start_new_session=True)


def run(root: Path) -> None:
    """The background runner: check the newest main until it is checked. After the lock is let go, main is read
    once more, so a merge whose start() found the lock still held is not missed."""
    while True:
        try:
            with file_lock(_lock(root), blocking=False):
                while due(root, cfg := load_config(root)) and (r := check_now(root, cfg)) is not None:
                    if r.get("result") == "deferred":   # not now; a merge or the watcher retries
                        return
        except BlockingIOError:
            return
        cfg = load_config(root)
        if not command(root, cfg) or not due(root, cfg):
            return


def due(root: Path, cfg: dict) -> bool:
    """main moved since the last checked commit by at least commands.main_check_every merges (1: moved at all)."""
    if pending(root, cfg):
        return False
    main = nightly.branch(cfg)
    last = (state(root).get("last") or {}).get("sha", "")
    sha = git("rev-parse", main, cwd=root)
    if sha == last or sha == (state(root).get("unchecked") or {}).get("hold"):
        return False
    if nightly.hours():         # once a night, however many merges
        return cfg_get(cfg, "commands.night_run", True) and not _not_tonight(root, cfg)     # nor after a merge
    every = int(cfg_get(cfg, "commands.main_check_every", 1) or 1)
    if every <= 1 or not last:
        return True
    return _merges(root, last, sha) >= every


def _not_tonight(root: Path, cfg: dict) -> str:
    """nightly.refusal, but a run that goes elsewhere (main_check_poll) and could not start in the night is still
    tried by day: it costs this machine nothing."""
    late = poll_command(root, cfg) and (state(root).get("unchecked") or {}).get("kind") == "deferred"
    return "" if late else nightly.refusal(root, cfg)


def _merges(root: Path, since: str, sha: str) -> int:
    """`merged` events that landed a commit in since..sha (all up to sha when since is empty)."""
    shas = set(git("rev-list", "--max-count=500", f"{since}..{sha}" if since else sha, cwd=root, check=False).split())
    return sum(1 for ev in read_events(root) if ev.get("kind") == "merged" and ev.get("head") in shas)


def _tickets(root: Path, since: str, sha: str) -> list[str]:
    """Tickets whose `merged` event landed a commit in since..sha."""
    rng = f"{since}..{sha}" if since else sha
    shas = set(git("rev-list", "--max-count=500", rng, cwd=root, check=False).split())
    out: list[str] = []
    for ev in read_events(root):
        if ev.get("kind") == "merged" and ev.get("head") in shas:
            out += [t for t in ev.get("tickets") or [] if t not in out]
    return out


def check_now(root: Path, cfg: dict) -> dict | None:
    """One run on main's current commit. None when off or that commit is already checked. A check that runs on this
    machine waits for the machine's heavy slot first, so it takes the main of when its turn comes; one that
    only starts a run elsewhere (commands.main_check_poll) does not wait."""
    cmd = command(root, cfg)
    if not cmd:
        return None
    wait = not poll_command(root, cfg)
    with slots.heavy_turn(root, cfg, "main check", ages=True) if wait else contextlib.nullcontext() as turn:
        return _check(root, cfg, cmd, {} if turn is None else slots.turn_env())


def _check(root: Path, cfg: dict, cmd: str, env: dict) -> dict | None:
    from agentrykit.merge import run_cmd
    from agentrykit.merge import timed_out as run_cmd_timed_out
    main = nightly.branch(cfg)
    sha = git("rev-parse", main, cwd=root)
    st = state(root)
    if (st.get("last") or {}).get("sha") == sha or pending(root, cfg) or _not_tonight(root, cfg):
        return None
    poll = poll_command(root, cfg)
    wt = state_dir(root) / "main-check-wt"
    if wt.exists():
        git("worktree", "remove", "--force", str(wt), cwd=root, check=False)
        shutil.rmtree(wt, ignore_errors=True)
    git("worktree", "prune", cwd=root, check=False)
    log = state_dir(root) / "logs" / f"main-check-{sha[:9]}-{time.strftime('%Y%m%d-%H%M%S')}.log"
    t0 = time.monotonic()
    try:
        git("worktree", "add", "--detach", str(wt), sha, cwd=root)
        with gatescript.prepared(root, cfg, cmd, wt) as c:
            rc, _tail = run_cmd(c, wt, timeout_min(cfg), log, nice=NICE, env={**os.environ, **env, "AK_FULL_OK": "main check"})
    finally:
        git("worktree", "remove", "--force", str(wt), cwd=root, check=False)
        shutil.rmtree(wt, ignore_errors=True)
    timed = run_cmd_timed_out(rc, _tail)
    if rc in (DEFERRED, DEFERRED_NEXT) and not timed:
        log_event(root, "main_check_deferred", sha=sha, log=str(log))
        _unchecked(root, cfg, st, sha, "deferred", _handle(log) or f"exit {rc}", hold=rc == DEFERRED_NEXT)
        return {"sha": sha, "result": "deferred", "rc": rc, "log": str(log)}
    if poll and not rc:
        handle = _handle(log)
        if handle and not re.search(r"not started|cannot", handle, re.I):   # "not started" is no handle
            st["pending"] = {"sha": sha, "handle": handle, "since": st.get("last_green", ""), "log": str(log),
                             "started": (t := time.time()), "polled": t, "at": time.strftime("%Y-%m-%d %H:%M")}
            _save(root, st)
            log_event(root, "main_check_started", sha=sha, handle=handle, log=str(log))
            nightly.record(root, cfg, sha)
            return {"sha": sha, "result": "pending", "handle": handle, "log": str(log)}
    if poll and not timed:    # the start failed or printed no handle: not red, nothing was checked
        rc = rc or 2
        result = "could not start"     # its own result, posted with the script's last line
    else:
        result = "timeout" if timed else "red" if rc else "green"
        nightly.record(root, cfg, sha)
    return _finish(root, cfg, st, sha, st.get("last_green", ""), result, rc, log, round(time.monotonic() - t0))


def outside(root: Path, cfg: dict, cmd: list[str], tree: str, done: dict, secs: int) -> dict | None:
    """A green run of commands.main_check started by hand through `ak slot run` clears a red mark: the same
    command from the top of a checkout without unsaved changes, on a commit of main that contains the red one.
    None = it says nothing about the mark. It never makes anything red."""
    from agentrykit.guard import _trusted_unwrap
    try:
        want, st, sha = command(root, cfg), state(root), done.get("commit", "")
        last = st.get("last") or {}
        if (not want or not sha or done.get("unsaved") != 0 or last.get("result") != "red" or poll_command(root, cfg)
                or (own := _trusted_unwrap(list(cmd))) != _trusted_unwrap(shlex.split(want))
                or any("=" in a for a in cmd[:len(cmd) - len(own)])):       # `env X=1 ...` may be another check
            return None
        for old, new in ((last["sha"], sha), (sha, nightly.branch(cfg))):
            if git("merge-base", old, new, cwd=root, check=False).strip() != git("rev-parse", old, cwd=root).strip():
                return None
        return _finish(root, cfg, st, sha, st.get("last_green", ""), "green", 0, f"ak slot run in {tree}", secs)
    except Exception as e:  # noqa: BLE001 - the run's own result stands, the mark stays as it was
        log_event(root, "main_check_error", error=f"run by hand: {type(e).__name__}: {e}"[:300])
        return None


def _ran_at(log: Path | str) -> str:
    """The commit the run says it ran on (the last `commit: <sha>` output line); "" when none."""
    try:
        hits = re.findall(r"^\s*commit: ([0-9a-f]{7,40})\s*$", Path(log).read_text(errors="replace"), re.M)
    except OSError:
        return ""
    return hits[-1] if hits else ""


def _where(r: dict) -> str:
    """"at <commit> (run <handle>)", the run's own commit; plus main's commit unchecked when they differ."""
    sha, at = r["sha"], r.get("ran_at") or r["sha"]
    s = f"at {at[:9]}" + (f" (run {r['handle']})" if r.get("handle") else "")
    if not sha.startswith(at) and not at.startswith(sha):
        s += f"; main {sha[:9]} itself is unchecked (no run finished on it)"
    return s


def _handle(log: Path) -> str:
    try:
        lines = [x.strip() for x in log.read_text(errors="replace").splitlines() if x.strip()]
    except OSError:
        return ""
    return lines[-1] if lines else ""


def _finish(root: Path, cfg: dict, st: dict, sha: str, since: str, result: str, rc: int, log: Path | str,
            secs: int, handle: str = "", tail: str = "") -> dict:
    """Record a result for `sha` and say it: red posts and files the ticket; timeout and error are not red."""
    r = {"sha": sha, "result": result, "rc": rc, "since": since,
         "tickets": _tickets(root, since, sha), "log": str(log), "secs": secs,
         "at": time.strftime("%Y-%m-%d %H:%M")}
    if handle:      # an async run: its handle and the commit it ran on
        r.update(handle=handle, ran_at=_ran_at(log) or sha)
    base = _base(st)
    st["last"] = r
    if result == "green":
        st["last_green"] = sha
    if result in ("green", "red"):
        st.pop("unchecked", None)   # a result clears it; the next problem posts again
    _save(root, st)
    if result == "could not start":
        why = _handle(Path(log)) or "no output"
        log_event(root, "main_check_error", sha=sha, error=f"could not start (rc {rc}): {why}"[:300], log=str(log))
        _unchecked(root, cfg, st, sha, "could not start", f"exit {rc}: {why}", base)
        return r
    if result == "no answer":
        why = f"no answer about it for {LOST_HOURS} h: {tail or 'no output'}"
        log_event(root, "main_check_error", sha=sha, error=why[:300], log=str(log))
        _unchecked(root, cfg, st, sha, "no answer", why, base)
    elif result == "timeout":     # not red: the machine was too busy, or the suite hangs; the next merge checks again
        log_event(root, "main_check_timeout", sha=sha, log=str(log), load=round(os.getloadavg()[0], 1))
        _unchecked(root, cfg, st, sha, "timeout", f"timed out after {round(secs / 60)} min", base)
    elif result == "red":
        log_event(root, "main_check_red", **{k: r[k] for k in ("sha", "since", "tickets", "log", "rc", "handle", "ran_at")
                                            if k in r})
        _post_red(root, cfg, r)
        _file_red(root, st, r)
    else:
        log_event(root, "main_check_green", sha=sha)
    return r


def poll_once(root: Path, cfg: dict, *, at: float | None = None) -> dict | None:
    """The watcher's duty: poll the pending async run when due; on its end record it, and start the next run when
    merges landed meanwhile. Returns the result when the run ended."""
    cmd = poll_command(root, cfg)
    if not cmd or not state(root).get("pending"):
        return None
    at = time.time() if at is None else at
    try:
        with file_lock(_lock(root), blocking=False):
            r = _poll(root, cfg, cmd, at)
    except BlockingIOError:
        return None
    if r and due(root, cfg):
        start(root, cfg)
    return r


def _poll(root: Path, cfg: dict, cmd: str, at: float) -> dict | None:
    from agentrykit.merge import TIMED_OUT
    st = state(root)
    p = st.get("pending")
    if not p or at - float(p.get("polled") or 0) < POLL_EVERY_SEC:
        return None
    log = Path(p["log"])
    lost = float(p.get("lost") or 0)            # time without an answer is not running time
    secs = round(at - float(p["started"]) - lost)
    try:
        out = subprocess.run(cmd.replace("{handle}", shlex.quote(p["handle"])), shell=True, cwd=root,
                             capture_output=True, text=True, timeout=POLL_TIMEOUT_SEC, stdin=subprocess.DEVNULL)
        rc, said, text = out.returncode, out.stdout, out.stdout + out.stderr
    except subprocess.TimeoutExpired:
        rc, said, text = -1, "", f"poll took over {POLL_TIMEOUT_SEC}s"
    with contextlib.suppress(OSError), log.open("a") as fh:
        fh.write(f"\n[ak main check poll {time.strftime('%Y-%m-%d %H:%M')} rc {rc}]\n{text}")
    if rc in (0, 1):
        del st["pending"]
        return _finish(root, cfg, st, p["sha"], p["since"], "green" if rc == 0 else "red", rc, log, secs,
                       p["handle"])
    if rc in (DEFERRED, DEFERRED_NEXT):          # the poll gave the run up for now (it made way for a release): never red
        del st["pending"]
        _save(root, st)
        log_event(root, "main_check_deferred", sha=p["sha"], handle=p["handle"], log=str(log))
        lines = [x.strip() for x in text.splitlines() if x.strip()]
        _unchecked(root, cfg, st, p["sha"], "deferred", lines[-1] if lines else f"poll of {p['handle']} exit {rc}",
                   hold=rc == DEFERRED_NEXT)
        return {"sha": p["sha"], "result": "deferred", "rc": rc, "log": str(log)}
    if rc == POLL_RUNNING:
        if secs > timeout_min(cfg) * 60:
            del st["pending"]
            return _finish(root, cfg, st, p["sha"], p["since"], "timeout", TIMED_OUT, log, secs, p["handle"])
        for k in ("silent_since", "why"):
            p.pop(k, None)
    else:
        p["lost"] = lost + at - float(p.get("polled") or at)
        p["silent_since"] = p.get("silent_since") or p.get("polled") or at
        lines = [x.strip() for x in (said or text).splitlines() if x.strip()]
        p["why"] = (lines[-1] if lines else f"poll exit {rc}")[:200]
        if at - float(p["silent_since"]) > LOST_HOURS * 3600:
            del st["pending"]
            return _finish(root, cfg, st, p["sha"], p["since"], "no answer", rc, log, secs, p["handle"], p["why"])
    p["polled"] = at
    _save(root, st)
    if rc != POLL_RUNNING:
        log_event(root, "main_check_poll_error", sha=p["sha"], handle=p["handle"], rc=rc, tail=text[-300:])
    return None


def _post_red(root: Path, cfg: dict, r: dict) -> None:
    rng = f"{r['since'][:9]}..{r['sha'][:9]}" if r["since"] else f"up to {r['sha'][:9]} (no green check yet)"
    body = (f"**main is red** {_where(r)}: `commands.main_check` failed ({r['rc']}). Range since the last "
            f"green check: {rng}; tickets merged in it: {', '.join(r['tickets']) or 'none found'}. Log: {r['log']}")
    _post(root, cfg, body, urgent=True)


def _post(root: Path, cfg: dict, body: str, *, urgent: bool) -> None:
    try:
        from agentrykit import channel as CH
        from agentrykit import roles as R
        if CH.enabled(cfg):
            CH.post(root, body, sender="ak main check", to=[R.top_role(cfg)], urgent=urgent)
    except Exception:  # noqa: BLE001 - the event and ak doctor still show it
        pass


def _base(st: dict) -> str:
    """The commit of the last green or red result."""
    last = st.get("last") or {}
    return last.get("sha", "") if last.get("result") in ("green", "red") else st.get("last_green", "")


def _unchecked(root: Path, cfg: dict, st: dict, sha: str, kind: str, reason: str, base: str | None = None,
               hold: bool = False) -> None:
    """No result for `sha`: remember main as unchecked since the first such commit; post each new reason once
    (not urgent), and escalate once (urgent) when it stays unchecked too long."""
    reason = reason[:300]
    u = st.get("unchecked") or {"sha": sha, "at": time.strftime("%Y-%m-%d %H:%M"), "t": time.time(),
                                "base": _base(st) if base is None else base}
    u["hold"] = sha if hold else ""     # nothing starts while main is still at this commit
    u.update(kind=kind, reason=reason, tick=time.time(), merges=_merges(root, u.get("base", ""), sha))
    # another pipeline id or sha is the same reason
    key = f"{kind}: " + re.sub(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b|\d+", "#", reason)
    new = key not in u.setdefault("posted", [])
    if new:
        u["posted"].append(key)
    st["unchecked"] = u
    _save(root, st)
    if new:
        _post(root, cfg, f"main check {kind} at {sha[:9]}: {reason}. Not red; main unchecked since {u['at']} "
                         f"({u['merges']} merges). Posted once per reason.", urgent=False)
    _escalate(root, cfg, st, time.time())


def _escalate(root: Path, cfg: dict, st: dict, at: float) -> None:
    u = st.get("unchecked")
    every = int(cfg_get(cfg, "commands.main_check_every", 1) or 1)
    late = at - float(u.get("t") or at) if u else 0
    if not u or u.get("escalated") or (late < ESCALATE_HOURS * 3 * 3600 if nightly.hours()   # the next night too
                                       else u.get("merges", 0) < 2 * every and late < ESCALATE_HOURS * 3600):
        return
    u["escalated"] = True
    _save(root, st)
    _post(root, cfg, f"**main unchecked** since {u['at']} ({u['merges']} merges, from {u['sha'][:9]}): the main "
                     f"check gave no result ({u['kind']}: {u['reason']}). Red tests can land unseen; fix what stops "
                     f"it (see `ak doctor`).", urgent=True)


_night_asked: dict[str, float] = {}


def night_once(root: Path, cfg: dict) -> None:
    """The watcher's duty: start the night's full run when main moved. By day this is one clock look."""
    now = time.monotonic()
    if not nightly.night() or now - _night_asked.get(str(root), -1e9) < RETRY_EVERY_SEC:
        return
    _night_asked[str(root)] = now
    if command(root, cfg) and due(root, cfg):
        start(root, cfg)


def unchecked_once(root: Path, cfg: dict, *, at: float | None = None) -> None:
    """The watcher's duty: while main is unchecked, every RETRY_EVERY_SEC count the merges since, escalate when
    due, and start a deferred check again (not only at the next merge)."""
    if not command(root, cfg) or not state(root).get("unchecked"):
        return
    at = time.time() if at is None else at
    retry = False
    try:
        with file_lock(_lock(root), blocking=False):
            st = state(root)
            u = st.get("unchecked")
            if not u or at - float(u.get("tick") or 0) < RETRY_EVERY_SEC:
                return
            u["tick"] = at
            u["merges"] = _merges(root, u.get("base", ""), git("rev-parse", nightly.branch(cfg), cwd=root))
            _save(root, st)
            _escalate(root, cfg, st, at)
            retry = u.get("kind") == "deferred"
    except BlockingIOError:     # a run is going: it records its own outcome
        return
    if retry and due(root, cfg):
        start(root, cfg)


def _file_red(root: Path, st: dict, r: dict) -> None:
    """One open "main check red" board ticket: a new one, or a note on the one still open."""
    rng = f"{r['since'][:9]}..{r['sha'][:9]}" if r["since"] else f"up to {r['sha'][:9]} (no green check yet)"
    text = (f"main check red {_where(r)} (rc {r['rc']}). Merges since the last green check: {rng}; tickets: "
            f"{', '.join(r['tickets']) or 'none found'}. Log: {r['log']}")
    try:
        from agentrykit.board import board_for
        b = board_for(root)
        tid = st.get("red_ticket", "")
        try:
            open_ = bool(tid) and b.get(tid).get("status") != "done"
        except Exception:  # noqa: BLE001 - gone or archived: file a new one
            open_ = False
        if open_:
            b.update(tid, note=text, by="ak main check")
        else:
            t = b.add("developer", "main check red", details=text, priority="P1", source="ak main check",
                      by="ak main check")
            st["red_ticket"] = t["id"]
            _save(root, st)
        log_event(root, "main_check_ticket", ticket=st["red_ticket"], new=not open_)
    except Exception as e:  # noqa: BLE001 - the post, the event and ak doctor still show it
        log_event(root, "main_check_error", error=f"ticket: {type(e).__name__}: {e}"[:300])


def _repaired(root: Path, st: dict) -> str:
    """Red, but its ticket is done: a repair is in, which only the next check can confirm."""
    try:
        from agentrykit.board import board_for
        tid = st.get("red_ticket", "")
        return f"; {tid} is done, no check has run since" if tid and board_for(root).get(tid).get("status") == "done" else ""
    except Exception:  # noqa: BLE001 - no such ticket any more: say what is known
        return ""


def status_line(root: Path) -> str:
    """The last result, for ak doctor ("" when it never ran)."""
    st = state(root)
    r, p = st.get("last"), st.get("pending")
    wait = ""
    if p:
        age = round((time.time() - float(p.get("started") or 0)) / 60)
        wait = f"run {p.get('handle', '')} on {p.get('sha', '')[:9]} pending for {age} min"
        if p.get("why"):
            since = time.strftime("%H:%M", time.localtime(float(p["silent_since"])))
            wait += f", no answer about it since {since} ({p['why']}); that time does not count"
    u = st.get("unchecked")
    unchecked = (f"main unchecked since {u.get('at', '')} ({u.get('merges', 0)} merges): {u.get('reason', '')}"
                 if u else "")
    if not r:
        return "; ".join(x for x in (unchecked, wait) if x)
    s = f"last check {'timed out' if r['result'] == 'timeout' else r['result']} {_where(r)} ({r.get('at', '')})"
    if r["result"] == "red":
        s += _repaired(root, st) + f"; tickets {', '.join(r.get('tickets') or []) or 'none found'}; log {r.get('log', '')}"
    s = f"{unchecked}; {s}" if unchecked else s
    return s + (f"; {wait}" if wait else "") + ("; running now" if busy(root) else "")


if __name__ == "__main__":
    run(Path(sys.argv[1]))
