"""Board sweep: evidence-based status moves and a drift report. No AI.

The watcher runs it every sweep.every_minutes (10) when sweep.enabled is on; `ak sweep [--dry]` and the board
pane's palette ("Board sweep: run now / dry run / drift report / set the live release") run it by hand.

Auto-moves (one note each, never repeated). A ticket's commits are the commits on project.main_branch whose
message names its id (fix: …, Merge … t779 …):
  * in-progress / triaged / new ticket with such a commit             -> review "merged <sha>; ships in the next release"
  * review ticket whose commit is inside a release tag that is LIVE   -> done   "shipped in <tag> (<sweep.live_label>)"
      except tickets whose title matches sweep.hold_regex (touch, keyboard, scroll, lag, reload, device …)
                                                                       -> stays review, note "<sweep.hold_note>"
  * review ticket whose commit is inside a tag that isn't live yet    -> note once "in <tag>; done when it's live"
  Tickets in sweep.skip_categories (release: closed by ops, not by a sha) and parked tickets are never moved.
Drift report (posted to the top chat on the channel, or delivered to it, when it changes):
  open tickets whose title names a release older than the live one, blocked tickets, in-progress tickets with no
  update for sweep.stale_hours (3; an umbrella is as fresh as its freshest child), review tickets older than
  sweep.review_hours (24) with no commit on main.
The live release is one tag in sweep.live_file (default <state>/live-version), written when the store shows it
live: `ak sweep --live v1.2.3`, or the palette's "Board sweep: set the live release".
Tags considered: `git tag --list <sweep.tag_glob>`. Report: <state>/watch/board-drift.txt.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import subprocess
import time
from pathlib import Path

from agentrykit._ccommon import cfg_get, log_event, state_dir

DEFAULT_HOLD = r"keyboard|\blag\b|touch|scroll|reload|swipe|long-press|tap target|on (his|her|their|the owner's) phone|device"
DEFAULT_TITLE_VERSION = r"\b(\d+)\.(\d+)\.(\d+)\b"
SENDER = "Board Sweep"


def _git(root: Path, *a: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True)


def _on(root: Path, sha: str, ref: str) -> bool:
    return _git(root, "merge-base", "--is-ancestor", sha, ref).returncode == 0


def ver_tuple(tag: str) -> tuple | None:
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)", tag or "")
    return tuple(map(int, m.groups())) if m else None


def live_file(root: Path, cfg: dict) -> Path:
    f = cfg_get(cfg, "sweep.live_file", "") or ""
    if not f:
        return state_dir(root) / "live-version"
    p = Path(os.path.expanduser(f))
    return p if p.is_absolute() else root / p


def report_file(root: Path) -> Path:
    d = state_dir(root) / "watch"
    d.mkdir(parents=True, exist_ok=True)
    return d / "board-drift.txt"


def read_live(root: Path, cfg: dict) -> str:
    try:
        return live_file(root, cfg).read_text().strip()
    except OSError:
        return ""


def set_live(root: Path, cfg: dict, tag: str) -> Path:
    tag = tag.strip()
    if not ver_tuple(tag):
        raise ValueError(f"{tag!r} is not a release tag (want v1.2.3)")
    f = live_file(root, cfg)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(tag + "\n")
    log_event(root, "live_version", tag=tag)
    return f


def _notes_text(t: dict) -> str:
    out = []
    for n in t.get("notes") or []:
        out.append(str(n.get("text", "")) if isinstance(n, dict) else str(n))
    return " ".join(out)


def _last_note(t: dict) -> str:
    ns = t.get("notes") or [""]
    n = ns[-1]
    if isinstance(n, dict):
        return f"{n.get('at', '')} {n.get('by', '')}: {n.get('text', '')}".strip()
    return str(n)


def _parse(s: str, now: dt.datetime) -> dt.datetime:
    try:
        d = dt.datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return now
    if d.tzinfo is None and now.tzinfo is not None:
        d = d.replace(tzinfo=now.tzinfo)
    elif d.tzinfo is not None and now.tzinfo is None:
        d = d.astimezone().replace(tzinfo=None)
    return d


def plan(root: Path, cfg: dict, tickets: list[dict], *, now: dt.datetime | None = None,
         live: str | None = None) -> tuple[list[tuple[str, str | None, str]], list[str]]:
    """What a sweep would do: ([(ticket, new status or None, note)], [drift lines]). Changes nothing."""
    now = now or dt.datetime.now().astimezone()
    live = read_live(root, cfg) if live is None else live
    main = cfg_get(cfg, "project.main_branch", "main") or "main"
    glob = cfg_get(cfg, "sweep.tag_glob", "v*") or "v*"
    tags = [t for t in _git(root, "tag", "--list", glob, "--sort=-v:refname").stdout.split() if t]
    hold = re.compile(cfg_get(cfg, "sweep.hold_regex", DEFAULT_HOLD) or r"(?!)", re.I)
    hold_note = cfg_get(cfg, "sweep.hold_note", "waiting for the owner's phone check") or ""
    live_label = cfg_get(cfg, "sweep.live_label", "live") or "live"
    skip = set(cfg_get(cfg, "sweep.skip_categories", ["release"]) or [])
    title_ver = re.compile(cfg_get(cfg, "sweep.title_version_regex", DEFAULT_TITLE_VERSION) or DEFAULT_TITLE_VERSION)
    stale_h = float(cfg_get(cfg, "sweep.stale_hours", 3) or 3)
    review_h = float(cfg_get(cfg, "sweep.review_hours", 24) or 24)
    by_id = {t["id"]: t for t in tickets}
    lv = ver_tuple(live)
    moves: list[tuple[str, str | None, str]] = []
    drift: list[str] = []
    for t in tickets:
        st = t.get("status", "")
        if st == "done":
            continue
        notes = _notes_text(t)
        n = t["id"].split("-")[1]
        merged = [c for c in _git(root, "log", main, "--format=%H", "-E", "-i",
                                  f"--grep=(^|[^0-9])(T-?){n}([^0-9]|$)").stdout.split() if c][:1]
        if t.get("category") in skip or st == "parked":
            pass
        elif merged and st in ("in-progress", "triaged", "new"):
            if "board sweep: merged" not in notes:
                moves.append((t["id"], "review", f"board sweep: merged {merged[-1][:9]} on main; ships in the next release"))
        elif merged and st == "review":
            tag_in = next((g for g in reversed(tags) if _on(root, merged[-1], g)), None)   # the oldest tag that has it
            if tag_in and lv and ver_tuple(tag_in) and ver_tuple(tag_in) <= lv:
                if hold.search(t.get("title", "")):
                    if hold_note not in notes:
                        moves.append((t["id"], None, f"board sweep: shipped in {tag_in} (live); {hold_note} "
                                                     "(device-verified rule)"))
                else:
                    moves.append((t["id"], "done", f"board sweep: shipped in {tag_in} ({live_label})"))
            elif tag_in and f"in {tag_in}; done when" not in notes:
                moves.append((t["id"], None, f"board sweep: in {tag_in}; done when it's live"))
        # drift report
        vers = [tuple(int(x) for x in g) for g in title_ver.findall(t.get("title", "")) if len(g) == 3]
        if lv and any(v >= lv for v in vers):
            vers = []      # the title also names the live (or a newer) release: not stale
        for v in vers:
            if lv and v < lv and st != "parked":
                drift.append(f"{t['id']} [{st}] names {v[0]}.{v[1]}.{v[2]} but {live} is live: {t.get('title', '')[:90]}")
                break
        upd = _parse(t.get("updated") or t.get("created") or "", now)
        # an umbrella (its notes name child tickets, e.g. "Build ticket T-12") is as fresh as its freshest child
        for cid in set(re.findall(r"\bT-(\d+)\b", notes)) - {n}:
            ch = by_id.get(f"T-{cid}")
            if ch and ch.get("updated"):
                upd = max(upd, _parse(ch["updated"], now))
        age_h = (now - upd).total_seconds() / 3600
        title = t.get("title", "")
        if st == "blocked":
            drift.append(f"{t['id']} BLOCKED {age_h:.1f} h: {title[:70]} | last: {_last_note(t)[:160]}")
        elif st == "in-progress" and age_h > stale_h:
            drift.append(f"{t['id']} in-progress, no update for {age_h:.0f} h: {title[:80]}")
        elif st == "review" and age_h > review_h and not merged:
            drift.append(f"{t['id']} in review {age_h:.0f} h, no commit on main: {title[:80]}")
    return moves, drift


def drift_body(drift: list[str], moved: int, now: dt.datetime) -> str:
    """The drift post, one line per finding."""
    return (f"**Board drift** ({now:%H:%M}, ak sweep; auto-moved {moved} ticket(s)). Fix these on the board:\n"
            + "\n".join(f"- {ln}" for ln in drift[:25]) + ("\n- …" if len(drift) > 25 else ""))


def tell_top(root: Path, cfg: dict, body: str) -> str:
    """Post the report to the top chat: on the channel when it is on, else straight to the chat (or outbox)."""
    from agentrykit import channel as CH
    from agentrykit import roles as R
    if CH.enabled(cfg):
        CH.post(root, body, sender=SENDER, to=[R.top_role(cfg)])
        return "channel"
    from agentrykit import watcher as W
    return W.deliver(root, cfg, body)


def run_once(root: Path, cfg: dict, *, dry: bool = False, now: dt.datetime | None = None,
             tickets: list[dict] | None = None) -> tuple[list[str], str]:
    """One sweep: apply the moves, write the report, tell the top chat when it changed.
    Returns (one line per move, the report)."""
    from agentrykit import board as B
    now = now or dt.datetime.now().astimezone()
    board = B.board_for(root, cfg)
    tickets = board.all() if tickets is None else tickets
    moves, drift = plan(root, cfg, tickets, now=now)
    lines = []
    for tid, status, note in moves:
        lines.append(f"{tid} -> {status or '(note)'}: {note}")
        if dry:
            continue
        try:
            board.update(tid, status=status, note=note, by="board sweep")
        except B.BoardError as e:          # an owner hold, or the ticket moved meanwhile
            lines[-1] += f"  (not applied: {e})"
    report = "\n".join(sorted(drift))
    if dry:
        return lines, report
    rf = report_file(root)
    old = rf.read_text() if rf.exists() else ""
    rf.write_text(report)
    if moves:
        log_event(root, "sweep", moves=len(moves))
    if report and report != old:
        tell_top(root, cfg, drift_body(drift, len(moves), now))
    return lines, report


def due(root: Path, cfg: dict, at: float | None = None) -> bool:
    if cfg_get(cfg, "sweep.enabled", False) is not True:
        return False
    at = time.time() if at is None else at
    stamp = state_dir(root) / "watch" / "sweep.at"
    try:
        every = float(cfg_get(cfg, "sweep.every_minutes", 10) or 10) * 60
        if at - float(stamp.read_text().strip() or 0) < every:
            return False
    except (OSError, ValueError):
        pass
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(f"{at}\n")
    return True


def watch_duty(root: Path, cfg: dict) -> None:
    if due(root, cfg):
        run_once(root, cfg)


# ---------------------------------------------------------------- the palette

def _cfg(ctx):
    from agentrykit._ccommon import load_config
    return load_config(ctx.root)


def palette_run(ctx, dry: bool) -> str:
    if ctx.root is None:
        return "Board sweep: open a project first"
    lines, report = run_once(ctx.root, _cfg(ctx), dry=dry)
    head = "would move" if dry else "moved"
    ctx.say(f"Board sweep ({head} {len(lines)}):\n" + ("\n".join(lines) or "nothing to move")
            + ("\n\nDrift:\n" + report if report else "\n\nNo drift."))
    return ""


def palette_drift(ctx) -> str:
    if ctx.root is None:
        return "Board sweep: open a project first"
    rf = report_file(ctx.root)
    text = rf.read_text() if rf.exists() else ""
    ctx.say("Board drift (last sweep):\n" + (text or "nothing") + f"\nlive release: {read_live(ctx.root, _cfg(ctx)) or 'not set'}")
    return ""


def palette_live(ctx) -> str:
    if ctx.root is None:
        return "Board sweep: open a project first"
    cfg = _cfg(ctx)
    tag = ctx.ask(f"Live release now {read_live(ctx.root, cfg) or '(not set)'}; new tag (e.g. v1.2.3, empty = keep): ").strip()
    if not tag:
        return ""
    try:
        set_live(ctx.root, cfg, tag)
    except ValueError as e:
        ctx.say(str(e))
        return ""
    ctx.say(f"live release: {tag}")
    return ""


# ---------------------------------------------------------------- CLI

def _cmd(a) -> int:
    from agentrykit._ccommon import load_config, repo_root
    root = repo_root()
    cfg = load_config(root)
    if a.live:
        try:
            print(f"live release: {a.live} ({set_live(root, cfg, a.live)})")
        except ValueError as e:
            print(f"ak sweep: {e}")
            return 2
        return 0
    lines, report = run_once(root, cfg, dry=a.dry)
    for ln in lines:
        print(("DRY " if a.dry else "") + ln)
    if a.dry or not lines:
        print(report or "no drift")
    return 0


def register(sub) -> None:
    p = sub.add_parser("sweep", help="board sweep: evidence-based moves + drift report (the watcher runs it "
                                     "when sweep.enabled)",
                       formatter_class=argparse.RawDescriptionHelpFormatter, description=__doc__)
    p.add_argument("--dry", "--dry-run", action="store_true", help="show what it would do; change nothing")
    p.add_argument("--live", metavar="TAG", help="record TAG as the release that is live now")
    p.set_defaults(func=_cmd)
