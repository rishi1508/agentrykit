"""Web sign-ins a browser ticket needs (an admin site, AWS SSO) are live before a worker claims it.

Without this a worker claims the ticket, then finds that the site's sign-in has expired.

- What is live: a chat (or the owner) that just signed in records it, `ak dispatch --signin hub` (lasts LIFETIME_H,
  8 h, or `--hours`); `--signin hub=none` records it gone. AWS SSO ("aws-sso") is read from the CLI's own token
  cache (~/.aws/sso/cache, its latest expiresAt), nothing to record. Machine-wide: `_home/signins.json`.
- What a ticket needs: a project's `dispatch.browser_signins` (e.g. ["hub"]) is needed by its `--wait-browser`
  tickets. One that is not live holds the ticket in the queue (dispatch skips it; it starts by itself on the
  pass after the sign-in is back); once per expiry Home hears which tickets, the owner on Slack only "please sign in".
- WARN_MIN (30) before a live sign-in expires, the owner is asked once to refresh it (the home ticker's pass), for
  every recorded site and every site a project lists.
"""
from __future__ import annotations

import datetime as _dt
import glob
import json
import os
from pathlib import Path

from agentrykit import util

LIFETIME_H = 8.0           # a common session length; `--hours` says otherwise
WARN_MIN = 30
AWS = "aws-sso"


def signins_file() -> Path:
    from agentrykit import capacity as CAP
    return CAP.home_state_dir() / "signins.json"


def _told_file() -> Path:
    from agentrykit import capacity as CAP
    return CAP.home_state_dir() / "signins-told.json"


def _read(f: Path) -> dict:
    try:
        d = json.loads(f.read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _when(s) -> _dt.datetime | None:
    try:
        t = _dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.astimezone()


def mark(site: str, ok: bool, hours: float | None = None, now: _dt.datetime | None = None,
         path: Path | None = None) -> dict:
    """Record `site` signed in now (live for `hours`, default LIFETIME_H) or signed out. Returns the record."""
    now = now or _dt.datetime.now().astimezone()
    f = path or signins_file()
    data = _read(f)
    rec = {"ok": bool(ok), "at": now.isoformat(timespec="seconds")}
    if ok:
        rec["expires"] = (now + _dt.timedelta(hours=LIFETIME_H if hours is None else hours)).isoformat(
            timespec="seconds")
    data[site] = rec
    util.atomic_write(f, json.dumps(data, indent=1) + "\n")
    return rec


def aws_expiry(cache: str | None = None) -> _dt.datetime | None:
    """The latest expiresAt of an AWS SSO access token in the CLI's cache (None = no token there)."""
    best = None
    for p in glob.glob(os.path.join(cache or os.path.expanduser("~/.aws/sso/cache"), "*.json")):
        d = _read(Path(p))
        if not d.get("accessToken"):
            continue
        t = _when(d.get("expiresAt"))
        if t and (best is None or t > best):
            best = t
    return best


def expiry(site: str, path: Path | None = None, aws_cache: str | None = None) -> tuple[bool, _dt.datetime | None]:
    """(known, expires) of `site`: known False = never recorded; expires None = recorded signed out."""
    if site == AWS:
        t = aws_expiry(aws_cache)
        if t is not None:
            return True, t
    rec = _read(path or signins_file()).get(site)
    if not isinstance(rec, dict):
        return False, None
    return True, (_when(rec.get("expires")) if rec.get("ok") else None)


def fix(site: str) -> str:
    if site == AWS:
        return "run `aws sso login` (dispatch reads its token itself)"
    return f"sign in again, then `ak dispatch --signin {site}`"


def dead(sites: list[str], now: _dt.datetime | None = None, path: Path | None = None,
         aws_cache: str | None = None) -> dict[str, str]:
    """site -> why it is not live, for the sites in `sites` that are not ({} = all live)."""
    now = now or _dt.datetime.now().astimezone()
    out = {}
    for s in sites:
        known, exp = expiry(s, path, aws_cache)
        if not known:
            out[s] = "never recorded"
        elif exp is None:
            out[s] = "signed out"
        elif exp <= now:
            out[s] = f"expired at {exp.astimezone():%H:%M} ({ago(now - exp)} ago)"
    return out


def ago(d: _dt.timedelta) -> str:
    m = max(0, int(d.total_seconds()) // 60)
    h, m = divmod(m, 60)
    return f"{h} h {m:02d} min" if h else f"{m} min"


def _once(key: str, now: _dt.datetime) -> bool:
    """True the first time `key` is seen (and remembers it); keys older than 2 days are dropped."""
    f = _told_file()
    told = _read(f)
    if key in told:
        return False
    told = {k: v for k, v in told.items()
            if (t := _when(v)) is not None and (now - t).total_seconds() < 2 * 86400}
    told[key] = now.isoformat(timespec="seconds")
    util.atomic_write(f, json.dumps(told, indent=1) + "\n")
    return True


def _name(site: str) -> str:
    return "AWS" if site == AWS else site


def _tell(owner: str, home: str, now: _dt.datetime) -> str:
    """The owner gets the plain request, Home the whole story. "" = the owner's went out, else why not."""
    from agentrykit import home as H
    from agentrykit import ownernote as ON
    err = ON.send("signin", owner, now.timestamp())
    H.say(home + (f" The owner was not asked: {err}." if err else " The owner was asked on Slack."), "ak")
    return err


def alert_held(project: str, held: list[tuple[str, str, str]], now: _dt.datetime | None = None,
               path: Path | None = None, aws_cache: str | None = None) -> list[str]:
    """[(ticket, priority, site)] dispatch holds for a dead sign-in: one DM per site and expiry (machine-wide; a
    later expiry or sign-out is a new one). Returns what was done, for the log."""
    now = now or _dt.datetime.now().astimezone()
    by_site: dict[str, list[str]] = {}
    for tid, pri, site in held:
        by_site.setdefault(site, []).append(f"{tid} ({pri})")
    did = []
    for site, ts in by_site.items():
        why = dead([site], now, path, aws_cache).get(site)
        if not why:
            continue
        rec = _read(path or signins_file()).get(site) or {}
        _known, exp = expiry(site, path, aws_cache)
        key = f"held:{site}:{exp.isoformat() if exp else rec.get('at', '')}"
        if not _once(key, now):
            continue
        err = _tell(f"Work is waiting because you are not signed in to {_name(site)} any more. "
                    f"Please sign in to {_name(site)} again at the computer.",
                    f"{project}: {', '.join(ts)} held in the queue: the {site} sign-in is {why}. "
                    f"To resume: {fix(site)}; it starts by itself once the sign-in is live.", now)
        did.append(f"sign-in {site}: owner DM" + (f" not sent: {err}" if err else " sent"))
    return did


def warn(sites: list[str], now: _dt.datetime | None = None, path: Path | None = None,
         aws_cache: str | None = None) -> list[str]:
    """WARN_MIN before a live sign-in expires: one DM per site and expiry. `sites` adds to the recorded ones."""
    now = now or _dt.datetime.now().astimezone()
    did = []
    for site in sorted(set(sites) | set(_read(path or signins_file()))):
        _known, exp = expiry(site, path, aws_cache)
        if exp is None or not (now < exp <= now + _dt.timedelta(minutes=WARN_MIN)):
            continue
        if not _once(f"warn:{site}:{exp.isoformat()}", now):
            continue
        err = _tell(f"Your {_name(site)} sign-in runs out at {exp.astimezone():%H:%M}. "
                    f"Please sign in to {_name(site)} again before then.",
                    f"The {site} sign-in expires in {ago(exp - now)} ({exp.astimezone():%H:%M}). "
                    f"Before work blocks: {fix(site)}.", now)
        did.append(f"sign-in {site}: expiry warning" + (f" not sent: {err}" if err else " sent"))
    return did


def tick(snaps: list[dict], now: _dt.datetime | None = None) -> list[str]:
    """The home ticker's pass: the expiry warnings, for recorded sites and those any project lists. Never raises."""
    try:
        from agentrykit import board as B
        sites: set[str] = set()
        for s in snaps:
            if not s.get("missing"):
                sites |= set(needed(B.kit_config(Path(s["root"]))))
        return warn(sorted(sites), now)
    except Exception as e:  # noqa: BLE001 - said in the tick log
        return [f"sign-in warning failed: {type(e).__name__}: {e}"]


def needed(cfg: dict) -> list[str]:
    v = cfg.get("dispatch", {}).get("browser_signins") or []
    return [v] if isinstance(v, str) else [str(x) for x in v]
