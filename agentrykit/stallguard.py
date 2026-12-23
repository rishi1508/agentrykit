"""Home never blocks on a question. Run by the machine ticker on every pass.

A chat that waits on the owner while the owner is away stops everything behind it: Home's main chat and each
project's top chat (its Assistant) are the chats the owner's messages and the kit's notes go through. So:

1. Detect, per chat: a question or dialog open on its screen (watcher.pending_prompt: a permission prompt, an
   AskUserQuestion, any Claude Code dialog with an option cursor)
   for STALL_SEC of awake time with no key from the owner in that pane for as long; or a message queued for it
   (`_home/outbox`) untaken for STALL_SEC (its input line never empty, or a dialog in the way).
2. Cancel the question: announced first (a project chat's to Home's main chat; Home's own goes in the Slack alert, since text typed into Home would land in the dialog), then Escape,
   then the chat is told TIMEOUT_NOTE through its queue. Escape again after ESC_AGAIN_SEC while the same question
   stays, ESC_MAX at most.
3. One Slack alert to the owner per stall (a question: by its text and since; a queue: by its oldest message),
   through the Slack outbox (`_home/slack-outbox/`, one `owner_note` file each; docs/ADDONS.md). Home's own
   queue has its own alarm (home_tick._home_stall_alarm), so here only Home's question and the project
   chats' queues. No outbox dir: the tick log says the alert could not go. A queue still stuck is alerted
   again every `[home] stall_realert_min` (120), and each queue alert lists what waits (the owner reads it in
   Slack; a draft is never typed over, the messages stay queued until the input line is clear).
4. After the laptop slept (sleepclock saw a nap end since the last pass): every queue is delivered again now and
   every running project's watcher is restarted (stop, then start by its pid file).

State between passes: `_home/stalls.json`. Ages leave out sleep (sleepclock.awake).
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from agentrykit import util
from agentrykit.sleepclock import awake

STALL_SEC = 600            # 10 min: a question unanswered, or a queued message untaken, this long is a stall
ESC_AGAIN_SEC = 60         # the same question still open this long after an Escape: Escape again
ESC_MAX = 3
TIMEOUT_NOTE = "question timed out, owner away: take your default or use Slack"


def _state_file() -> Path:
    from agentrykit import projects as PJ
    return PJ.home_dir() / "stalls.json"


def _load() -> dict:
    try:
        st = json.loads(_state_file().read_text())
    except (OSError, ValueError):
        st = {}
    return st if isinstance(st, dict) else {}


# ---------------------------------------------------------------- Slack (3)

def slack(text: str, now: float | None = None) -> str:
    """One owner_note into the Slack outbox. "" = queued for Slack, else why not."""
    from agentrykit import projects as PJ
    box = PJ.home_dir() / "slack-outbox"
    if not box.is_dir():
        return "no slack-outbox to tell the owner"
    stamp = int(time.time() if now is None else now)
    f = box / f"stall-{stamp}.json"
    n = 1
    while f.exists():
        f, n = box / f"stall-{stamp}-{n}.json", n + 1
    util.atomic_write(f, json.dumps({"id": f.stem, "kind": "owner_note", "text": text[:3000]},
                                    ensure_ascii=False) + "\n", mode=0o600)
    return ""


# ---------------------------------------------------------------- the chats and what they show (1)

def chats(snaps: list[dict]) -> list[dict]:
    """Home's main chat and every project's running top chat: {id, name, pane, key, role, project}."""
    from agentrykit import home as H
    from agentrykit import chatpane as CP
    out = []
    try:
        hp = CP.home_pane()
    except Exception:  # noqa: BLE001 - no tmux: no Home chat
        hp = None
    if hp and not hp.get("dead"):
        out.append({"id": "home", "name": "Home", "pane": hp["pane"], "key": H.OUTBOX_KEY,
                    "role": H.OUTBOX_ROLE, "project": ""})
    for s in snaps:
        if s.get("top_pane") and not s.get("missing"):
            out.append({"id": s["key"], "name": f"{s['name']} ({s.get('top_name') or 'its top chat'})",
                        "pane": s["top_pane"], "key": s["key"], "role": s.get("top_role", ""), "project": s["key"]})
    return out


def question(screen: str) -> str | None:
    """The open question or dialog at the bottom of a chat's screen, else None (one the kit answers itself is left out)."""
    from agentrykit import logins
    from agentrykit import watcher as W
    if logins.get().own_prompt(screen or ""):
        return None
    return W.pending_prompt(screen or "")


def _capture(pane: str) -> str:
    from agentrykit import watcher as W
    return W._capture(pane) or ""


def _owner_quiet(pane: str, seconds: float) -> bool:
    from agentrykit import watcher as W
    return not W.owner_active(pane, seconds)


def _escape(pane: str) -> None:
    from agentrykit import launch as L
    L.tmux("send-keys", "-t", pane, "Escape", check=False)


def _oldest(key: str, role: str) -> tuple[int, str]:
    """(how many wait for this chat, the oldest one's "at")."""
    from agentrykit import projects as PJ
    ms = PJ.outbox(key).get(role, [])
    return len(ms), min((str(m.get("at", "")) for m in ms), default="")


def waiting_list(msgs: list[dict], limit: int = 2000) -> str:
    """What waits, oldest first, one line each ("19 Dec 18:39 [by] text"), for an owner alert: the owner
    reads the messages in Slack while the chat cannot take them. Clipped to `limit` chars, "+N more" when cut."""
    def when(m):
        t = _ts(str(m.get("at", "")))
        return time.strftime("%d %b %H:%M", time.localtime(t)) if t is not None else "?"
    ms = sorted(msgs, key=lambda m: _ts(str(m.get("at", ""))) or 0.0)
    out: list[str] = []
    for i, m in enumerate(ms):
        line = f"{when(m)} [{m.get('by', '?')}] {str(m.get('text', ''))[:300]}"
        if sum(len(x) + 1 for x in out) + len(line) > limit:
            out.append(f"+{len(ms) - i} more in the queue")
            break
        out.append(line)
    return "\n".join(out)


def _listing(key: str, role: str) -> str:
    from agentrykit import projects as PJ
    return waiting_list(PJ.outbox(key).get(role, []))


def realert_sec() -> float:
    """[home] stall_realert_min in seconds (0 = alert once per stall)."""
    from agentrykit import registry as R
    return float(R.home_value("stall_realert_min") or 0) * 60


def _tell_chat(c: dict, text: str) -> str:
    """Say `text` to the chat through its queue (typed when its line is empty, else delivered by a later pass)."""
    from agentrykit import home as H
    from agentrykit import projects as PJ
    if c["id"] == "home":
        return H.say(text, "ak home tick")
    return PJ.say(c["project"], None, text)


def _announce(c: dict, text: str) -> None:
    """A project chat's cancel is told to Home's main chat first; Home's own is not typed into Home."""
    if c["id"] == "home":
        return
    from agentrykit import home as H
    H.say(text, "ak home tick")


def _ts(at: str) -> float | None:
    import datetime as _dt
    try:
        t = _dt.datetime.fromisoformat(at)
    except (TypeError, ValueError):
        return None
    return (t if t.tzinfo else t.astimezone()).timestamp()


def check(snaps: list[dict], now: float | None = None, *, rows=None, capture=None, owner_quiet=None, waiting=None,
          escape=None, tell=None, announce=None, alert=None, aged=None, state: dict | None = None,
          listing=None, realert_s: float | None = None) -> list[str]:
    """One look at every chat that must never block (1-3). Returns what it did, for the tick log."""
    from agentrykit import watcher as W
    now = time.time() if now is None else now
    rows = chats(snaps) if rows is None else rows
    capture, owner_quiet, waiting = capture or _capture, owner_quiet or _owner_quiet, waiting or _oldest
    escape, tell, announce, alert = escape or _escape, tell or _tell_chat, announce or _announce, alert or slack
    aged, listing = aged or awake, listing or _listing
    save = state is None
    st = _load() if state is None else state
    did: list[str] = []
    live = set()
    for c in rows:
        cid, pane, name = c["id"], c["pane"], c["name"]
        live.add(cid)
        e = st.get(cid) if isinstance(st.get(cid), dict) else {}
        screen = capture(pane)
        q = question(screen)
        if not q:
            if e.get("q"):
                did.append(f"{name}: the open question has passed")
            for k in ("q", "q_since", "esc", "esc_at", "q_alerted"):
                e.pop(k, None)
        else:
            if e.get("q") != q:
                e.update(q=q, q_since=now, esc=0, esc_at=0)
                e.pop("q_alerted", None)
            open_s = aged(e["q_since"], now)
            if open_s >= STALL_SEC and owner_quiet(pane, STALL_SEC):
                mins = int(open_s // 60)
                stall = f"{e['q_since']:.0f}"
                if e.get("q_alerted") != stall:          # (3) before the first key: the alert is the announcement
                    e["q_alerted"] = stall
                    why = alert(f"agentrykit: {name} has had a question open {mins} min with no key from you: "
                                f"\"{q[-200:]}\". The kit is cancelling it (Esc) and telling the chat to take "
                                "its default or use Slack.")
                    did.append(f"{name}: Slack alert " + (f"not sent: {why}" if why else "sent") + " (open question)")
                n = int(e.get("esc", 0))
                if n < ESC_MAX and now - float(e.get("esc_at", 0)) >= ESC_AGAIN_SEC:
                    if n == 0:
                        try:
                            announce(c, f"The kit is cancelling the open question in {name} (pane {pane}): nobody "
                                        f"answered it in {mins} min. Do not press keys there.")
                        except Exception:  # noqa: BLE001 - a line not sent never stops the cancel
                            pass
                    escape(pane)
                    e.update(esc=n + 1, esc_at=now)
                    did.append(f"{name}: pressed Esc on a question open {mins} min, owner away ({n + 1} of {ESC_MAX})")
                    if n == 0:
                        try:
                            got = tell(c, TIMEOUT_NOTE)
                            did.append(f"{name}: told it \"{TIMEOUT_NOTE}\" ({got})")
                        except Exception as ex:  # noqa: BLE001 - said in the log, the pass goes on
                            did.append(f"{name}: could not tell it the question timed out: {ex}")
        count, at = waiting(c["key"], c["role"]) if c["id"] != "home" else (0, "")  # Home has its own alarm
        t = _ts(at) if count else None
        if t is None:
            e.pop("queue_alerted", None)
            e.pop("queue_alerted_t", None)
        elif q:
            pass                                        # the question is the stall: its alert covers the queue
        elif aged(t, now) >= STALL_SEC and (e.get("queue_alerted") != at or _due_again(e, now, aged, realert_s)):
            again = e.get("queue_alerted") == at        # still stuck: say it again, every stall_realert_min
            e.update(queue_alerted=at, queue_alerted_t=now)
            mins = int(aged(t, now) // 60)
            draft = W.read_screen(screen)["draft"]
            where = ("no input line on screen" if draft is None
                     else "an unsent draft sits on its input line; nothing is typed over it" if draft
                     else "the chat did not take them")
            what = listing(c["key"], c["role"])
            why = alert(f"agentrykit: {'still ' if again else ''}{count} message(s) for {name} have waited {mins} "
                        f"min untaken ({where}). They stay queued and go in once its input line is clear."
                        + (f" Waiting:\n{what}\n" if what else " ")
                        + "Look at that chat, or answer here.")
            did.append(f"{name}: Slack alert " + (f"not sent: {why}" if why else "sent")
                       + f" ({count} message(s) untaken {mins} min{', again' if again else ''})")
        if e:
            st[cid] = e
        else:
            st.pop(cid, None)
    for k in [k for k in st if not k.startswith("_") and k not in live]:
        del st[k]
    if save:
        util.atomic_write(_state_file(), json.dumps(st, indent=1) + "\n")
    return did


def _due_again(e: dict, now: float, aged, realert_s: float | None) -> bool:
    """The queue alert for this same oldest message went out stall_realert_min ago (awake time)."""
    gap = realert_sec() if realert_s is None else realert_s
    return bool(gap) and aged(float(e.get("queue_alerted_t") or now), now) >= gap


# ---------------------------------------------------------------- after sleep (4)

def woke(now: float | None = None, *, naps=None, state: dict | None = None) -> float:
    """The end of a nap that ended since the last call (0.0 = none). The first call is a baseline."""
    from agentrykit import sleepclock
    now = time.time() if now is None else now
    got = (naps or sleepclock.naps)(now)
    last = max((e for _s, e in got), default=0.0)
    save = state is None
    st = _load() if state is None else state
    seen = st.get("_nap_end")
    st["_nap_end"] = max(last, float(seen or 0))
    if save:
        util.atomic_write(_state_file(), json.dumps(st, indent=1) + "\n")
    return last if seen is not None and last > float(seen) else 0.0


def after_sleep(snaps: list[dict], *, deliver_home=None, deliver=None, stop=None, start=None) -> list[str]:
    """The machine just woke: deliver every queue now and restart every running project's watcher."""
    from agentrykit import home_tick as HT
    from agentrykit import watcher as W
    deliver_home, deliver = deliver_home or HT._deliver_home, deliver or HT._deliver_outbox
    stop, start = stop or W.stop, start or W.start
    did = ["woke from sleep: delivering every queue again, restarting the watchers"]
    try:
        did += deliver_home()
    except Exception as e:  # noqa: BLE001 - say it, go on
        did.append(f"Home: delivery after sleep failed: {e}")
    for s in snaps:
        if s.get("missing") or s.get("paused"):
            continue
        if s.get("top_pane") and s.get("outbox"):
            try:
                n = deliver(s["key"], s["top_role"], s["top_pane"], Path(s["root"]))
                if n:
                    did.append(f"{s['name']}: typed {n} waiting message(s) after sleep")
            except Exception as e:  # noqa: BLE001
                did.append(f"{s['name']}: delivery after sleep failed: {e}")
        if s.get("top_pane") or s.get("workers") or s.get("watcher"):
            try:
                stop(Path(s["root"]))
                start(Path(s["root"]))
                did.append(f"{s['name']}: restarted its watcher after sleep")
            except Exception as e:  # noqa: BLE001
                did.append(f"{s['name']}: watcher restart after sleep failed: {e}")
    return did


def tick(snaps: list[dict], now: float | None = None) -> list[str]:
    """The ticker's call: after a nap, recover first; then look for stalls. Never raises."""
    did: list[str] = []
    try:
        if woke(now):
            did += after_sleep(snaps)
    except Exception as e:  # noqa: BLE001 - said in the tick log
        did.append(f"after-sleep check failed: {type(e).__name__}: {e}")
    try:
        did += check(snaps, now)
    except Exception as e:  # noqa: BLE001
        did.append(f"stall check failed: {type(e).__name__}: {e}")
    return did
