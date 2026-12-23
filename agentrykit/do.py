"""`ak do "task"`: one task, no setup. Feels like a normal Claude Code session.

  1. adds a ticket for the task and claims it (no lead, no dispatch, no tmux)
  2. makes the ticket's worktree and runs one lean worker in THIS terminal
  3. when the worker exits: commits anything it left, shows the diff against main
  4. asks "Merge through the gate? [y/N]" (default N; `--yes` for scripts), then `ak merge`
  5. removes the worktree when everything in it is committed; a branch that did not land is kept.
     If anything is still uncommitted (the final commit failed, say on a pre-commit hook), the
     worktree is kept too and its path is printed and noted on the ticket: nothing is deleted.

Exit codes: 0 merged (or the worker finished and changed nothing), 1 gate red, 2 conflict,
3 cannot start (also: the worker failed and changed nothing, or failed at all under --yes, or the final commit
failed),
4 frozen, 5 declined (main untouched), 6 gate timed out (not red; run ak merge again later).
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Callable

from agentrykit import board as B
from agentrykit import logins
from agentrykit import merge as M
from agentrykit import worktree as W
from agentrykit._ccommon import cfg_get, git, ticket_branch

DECLINED = 5
ONESHOT_RULES = (
    "ONE-SHOT (`ak do`): a person is waiting at this terminal. Build and commit on this branch. Do NOT run "
    "`ak merge` and do not set the ticket's status: when you exit, `ak do` shows the diff and the person decides "
    "whether it goes through the gate. Last command: `ak retire` (it closes this chat).")


def pid_file(state: Path, tid: str) -> Path:
    return state / "oneshot" / f"{tid}.pid"


def run_worker(argv: list[str], env: dict[str, str], cwd: Path, pidf: Path) -> int:
    """Run claude in the foreground; Ctrl-C belongs to claude, not to us."""
    old = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        p = subprocess.Popen(argv, cwd=cwd, env=env)
        pidf.parent.mkdir(parents=True, exist_ok=True)
        pidf.write_text(str(p.pid))
        return p.wait()
    finally:
        signal.signal(signal.SIGINT, old)
        pidf.unlink(missing_ok=True)


def ask_yes_no(question: str) -> bool:
    if not sys.stdin.isatty():
        print(f"{question} N (no terminal; pass --yes to merge from a script)")
        return False
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def show_diff(wt: Path, main: str) -> None:
    from agentrykit import diffview, term
    try:
        diffview.show(diffview.text(wt, main, "HEAD", term.colour_on(sys.stdout)))
    except RuntimeError as e:
        print(f"(diff failed: {e})")


def _porcelain(wt: Path) -> set[str]:
    """One "XY path" record per changed path, from `status -z`: nothing stripped (" M app.py" keeps its leading
    space), nothing quoted (paths with spaces), and a rename is its new path (the old one follows it as a bare
    record, which is dropped)."""
    return parse_porcelain(git("status", "--porcelain", "-z", "--untracked-files=all", cwd=wt, raw=True))


def parse_porcelain(out: str) -> set[str]:
    recs, skip = set(), False
    for rec in out.split("\0"):
        if skip:
            skip = False
        elif rec:
            recs.add(rec)
            skip = rec[0] in "RC" or rec[1] in "RC"
    return recs


def _leftover_paths(wt: Path, before: set[str]) -> list[str]:
    return sorted({rec[3:] for rec in _porcelain(wt) - before})


def commit_leftovers(wt: Path, tid: str, title: str, before: set[str] = frozenset()) -> bool:
    """Commit what the worker changed but did not commit; files the setup step made (`before`) stay out."""
    recs = _porcelain(wt) - before
    if not recs:
        return False
    paths = sorted({rec[3:] for rec in recs if rec[:2] != "D "})   # a `git rm` is staged already
    if paths:
        git("add", "-A", "--", *paths, cwd=wt)
    if not git("diff", "--cached", "--name-only", cwd=wt):
        return False
    git("commit", "-q", "-m", f"{title} ({tid}, left uncommitted by the worker)", cwd=wt)
    return True


def _uncommitted(wt: Path, before: set[str]) -> list[str]:
    """What sits in the worktree uncommitted, beyond what the setup step made. Never raises: when git
    cannot say, the answer is "something", so the caller keeps the worktree."""
    try:
        return _leftover_paths(wt, before)
    except Exception:
        return ["(git status failed)"]


def _clone_porcelain(root: Path, tid: str) -> set[str]:
    from agentrykit import clones
    return parse_porcelain(clones.status(root, tid))


def _commit_clone_leftovers(root: Path, tid: str, title: str, before: set[str]) -> bool:
    """commit_leftovers for a strict-tier clone: the agent commits, the owner only names the paths."""
    from agentrykit import clones
    recs = _clone_porcelain(root, tid) - before
    paths = sorted({rec[3:] for rec in recs if rec[:2] != "D "})
    if not recs:
        return False
    clones.commit(root, tid, f"{title} ({tid}, left uncommitted by the worker)", paths)
    return True


def _clone_uncommitted(root: Path, tid: str, before: set[str]) -> list[str]:
    try:
        return sorted({rec[3:] for rec in _clone_porcelain(root, tid) - before})
    except Exception:
        return ["(git status failed)"]


MAX_TOOL_RESTARTS = 2
WORKER_OK = (0, 143, -15)  # finished, or closed by `ak retire`


def _tool_restart(board: B.Board, tid: str, before: list[str], yes: bool, ask, log) -> bool:
    """After the worker exits: did it get (or ask for) a tool it lacked? True = start it again with it.
    A request the config did not grant is put to the person at the terminal; --yes never grants one."""
    from agentrykit import toolgrant as TG
    t = board.get(tid)
    req = t.get("tool_request") or {}
    if req:
        names = ", ".join(req.get("tools") or [])
        if not yes and ask(f"The worker asks for {names} ({req.get('why', '')}). Allow it and restart the worker?"):
            TG.grant(board, tid, by="ak do")
            return True
        TG.deny(board, tid, "refused at the terminal (ak do)", by="ak do")
        log(f"Tool {names} refused.")
        return False
    return bool(set(t.get("tools") or []) - set(before))


def _say(text: str) -> None:
    print(text, flush=True)


def do(root: Path, task: str, *, role: str = "developer", yes: bool = False, model: str = "", effort: str = "",
       account: str = "", worker: Callable[..., int] = run_worker, ask: Callable[[str], bool] = ask_yes_no,
       show: Callable[[Path, str], None] = show_diff, log: Callable[[str], None] = _say) -> int:
    cfg = B.kit_config(root)
    state = B.kit_state_dir(root, cfg)
    main = cfg_get(cfg, "project.main_branch", "main")
    # refuse before spending a worker on a change that could never land
    if not cfg_get(cfg, "commands.gate", ""):
        log("ak do: no gate configured. The gate is what keeps main safe; set one first: "
            "ak config set commands.gate '<build && lint && test>'")
        return M.CANNOT
    from agentrykit import stop, trust
    if not trust.allowed(root, cfg, "commands.gate"):   # the gate would refuse after the worker ran
        log(f"ak do: {trust.refusal('commands.gate')}")
        return M.CANNOT
    if stop.is_paused(root):
        log("ak do: this project is stopped; `ak resume` starts it again")
        return M.CANNOT
    why = M.is_frozen(root)
    if why:
        log(f"ak do: merges are frozen ({why}); `ak freeze off` first")
        return M.FROZEN
    if role not in cfg.get("roles", {}):
        log(f"ak do: role {role!r} is not in the config")
        return M.CANNOT
    from agentrykit import budget
    over = budget.stop_reason(budget.daily_cap(cfg), budget.spend_today(root, cfg, state) if budget.daily_cap(cfg) else None)
    if over:
        log(f"ak do: {over}")
        return M.CANNOT

    from agentrykit import dispatch as D, launch as L
    title = " ".join(task.split())
    title = title if len(title) <= 72 else title[:71] + "…"
    board = B.Board(state)
    # added in-progress and owned at once, so a running `ak dispatch` never starts a second worker for it
    t = board.add(role, title, scope=task, source="ak do", status="in-progress", model=model)
    tid = t["id"]
    name = D.worker_name(cfg, role, tid)
    t = board.update(tid, owner=name, claim={"at": B.now(), "owner": name, "account": account, "pane": ""},
                     note=f"claimed by {name} (ak do)", by="ak do")
    log(f"{tid}: {title}")
    wt = None
    before: set[str] = set()
    strict = W.strict_clones()      # the worker gets a clone as ak-agent; the owner's side sees bundles only
    side = None                     # strict: the owner's worktree of the branch brought back from the clone
    try:
        wt = W.new(root, tid, cfg=cfg)
        before = _clone_porcelain(root, tid) if strict else _porcelain(wt)

        def command(t: dict) -> tuple[list[str], dict[str, str]]:
            packet = D.build_packet(root, cfg, t, name, worktree=wt) + "\n" + ONESHOT_RULES + "\n"
            m, e = D.model_for(cfg, role, t)
            argv, env = L.build_command(root, cfg, state, role, ticket=tid, account=account, model=model or m,
                                        effort=effort or e, name=name, message=packet, cwd=wt)
            env["AGENTRYKIT_ONESHOT"] = "1"
            return argv, env

        argv, env = command(t)
        if worker is run_worker and not strict:
            if not shutil.which("claude", path=env.get("PATH")):
                raise L.LaunchError("claude is not on PATH")
            if cfg.get("launch", {}).get("pretrust", True):
                L.pretrust(root, env, record=state / "pretrusted.json")
        log(f"Worker {name} in {wt}. When it finishes (or you leave the chat) you get the diff.")
        restarts = 0
        while True:
            granted = list(board.get(tid).get("tools") or [])
            if strict:     # akd holds the command line; this process is the "pane" its entry runs under
                L.attach_launch(L.agent_launch(root, cfg, role, tid, argv, env, wt), os.getpid())
                rc = worker(L.AGENT_ENTRY, dict(os.environ), root, pid_file(state, tid))
            else:
                rc = worker(argv, env, wt, pid_file(state, tid))
            if rc not in WORKER_OK:
                log(f"(the worker exited with {rc})")
            if not _tool_restart(board, tid, granted, yes, ask, log) or restarts >= MAX_TOOL_RESTARTS:
                break
            restarts += 1
            log("Restarting the worker with the new tool; it resumes from its checkpoint.")
            argv, env = command(board.get(tid))
        if (_commit_clone_leftovers(root, tid, title, before) if strict else commit_leftovers(wt, tid, title, before)):
            log("Committed what the worker left uncommitted.")
        if strict:
            from agentrykit import clones
            ahead = 1 if clones.bring_back(root, tid, cfg) else 0
        else:
            ahead = int(git("rev-list", "--count", f"{main}..HEAD", cwd=wt) or 0)
        if not ahead and rc not in WORKER_OK:
            # a worker that died without changing anything (bad API key, crash) did not do the task
            board.update(tid, status="blocked", by="ak do",
                         note=f"ak do: the worker failed (exit {rc}) and changed nothing; the task is not done")
            log(f"The worker failed (exit {rc}) and changed nothing. {tid} is blocked, not done.")
            return M.CANNOT
        if rc not in WORKER_OK and yes:
            # nobody looks at the diff under --yes: half-done work from a failed worker never lands unseen
            board.update(tid, status="blocked", by="ak do",
                         note=f"ak do: the worker failed (exit {rc}); not merged, branch {ticket_branch(tid)} kept")
            log(f"The worker failed (exit {rc}); {tid} is blocked and nothing was merged.")
            return M.CANNOT
        if not ahead:
            board.update(tid, status="done", note="ak do: no changes", by="ak do")
            log("No changes; nothing to merge.")
            return M.OK
        if strict:
            from agentrykit import clones
            git("branch", "-f", ticket_branch(tid), clones.INCOMING + tid, cwd=root)
            side = W.new_worktree(root, tid, cfg=cfg, setup=False)   # to show the diff only; nothing runs in it
        show(side or wt, main)
        if not (yes or ask(f"Merge {tid} into {main} through the gate?")):
            board.update(tid, status="parked", note=f"ak do: declined; branch {ticket_branch(tid)} kept",
                         by="ak do")
            log(f"Not merged; {main} is untouched.")
            return DECLINED
        log("Running the gate…")
        # files the setup step made are not the worker's; anything else untracked would have been committed above
        if strict:      # approved; the gate still runs as ak-gate, never as the owner
            from agentrykit import strict_merge
            res = strict_merge.land(root, tid, cfg=cfg, chat=False)
        else:
            res = M.merge_one(root, wt, cfg=cfg, allow_untracked={x[3:] for x in before if x.startswith("?? ")})
        log(res.message)
        if res.code == M.OK and not strict:   # the work landed; what is untracked now the gate made
            before |= {x for x in _porcelain(wt) if x.startswith("?? ")}
        if res.code == M.OK and res.pr_url:
            board.update(tid, status="review", note=f"ak do: PR {res.pr_url}", by="ak do")
        elif res.code == M.OK:
            board.update(tid, status="done", by="ak do")
        else:
            board.update(tid, status="blocked", note=f"ak do: not merged (exit {res.code}); "
                                                      f"branch {ticket_branch(tid)} kept", by="ak do")
        return res.code
    except Exception as ex:
        left = (_clone_uncommitted(root, tid, before) if strict else _uncommitted(wt, before)) if wt else []
        kept = f"; uncommitted work kept in {wt}" if left else ""
        board.update(tid, status="blocked", note=f"ak do: {ex}{kept}", by="ak do")
        log(f"ak do: {ex}")
        return M.CANNOT
    finally:
        if side is not None:   # the owner's checkout of the brought-back branch; the branch itself is kept
            try:
                W.remove_worktree(root, tid, force=True, cfg=cfg)
            except Exception as ex:
                log(f"ak do: could not remove {side}: {ex}")
        if wt is not None:
            left = _clone_uncommitted(root, tid, before) if strict else _uncommitted(wt, before)
            if left:  # never force-remove a worktree that still holds uncommitted work
                log(f"Worktree {wt} kept: {len(left)} uncommitted file(s) ({', '.join(left[:5])}"
                    f"{', …' if len(left) > 5 else ''}). Commit them there, then `ak merge --ticket {tid}`; "
                    f"or `ak wt rm {tid} --force` to drop them.")
            else:
                try:
                    W.remove(root, tid, force=True, cfg=cfg)
                except Exception as ex:  # cleanup must never hide the result
                    log(f"ak do: could not remove {wt}: {ex}")
            br = ticket_branch(tid)
            if git("branch", "--list", br, cwd=root):
                log(f"Branch {br} kept: `git diff {main}...{br}` to look again, `ak wt new {tid} && ak merge --ticket "
                    f"{tid}` to land it through the gate (the ticket follows), `git branch -D {br}` to drop it.")


def _cmd(a) -> int:
    root = B.project_root()
    return do(root, " ".join(a.task), role=a.role, yes=a.yes, model=a.model or "", effort=a.effort or "",
              account=a.account or "")


def register(sub) -> None:
    p = sub.add_parser("do", help="one task, no setup: a worker in a worktree, then the diff and a y/N merge",
                       description="Adds a ticket, runs one worker in this terminal (no tmux, no lead), shows the "
                                   "diff, merges through the gate if you say y, and removes the worktree.")
    p.add_argument("task", nargs="+", help="what to do, in plain words")
    p.add_argument("--yes", "-y", action="store_true", help="merge without asking (for scripts); the gate still runs")
    p.add_argument("--role", default="developer")
    p.add_argument("--model")
    p.add_argument("--effort")
    p.add_argument("--account", help=logins.get().account_help)
    p.set_defaults(func=_cmd)
