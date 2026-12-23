"""`ak home boot`: what login runs, so the owner does nothing after turning the laptop on.

    ak home boot [--dry-run]      # bring back what was up at shutdown (--dry-run: say what, start nothing)
    ak home boot --install        # write and enable the systemd user unit that runs it at login

1. Read `_home/overview.json`, the machine ticker's last pass before shutdown: every project whose watcher ran
   (and is not paused) was up. It is read first, before the new ticker's first pass rewrites it.
2. Wait (up to 2 min) for the network, then `ak up --no-attach` in each of those projects: cockpit, watcher and
   dispatch, the Assistant resumed (launch resumes a chat by its session id). Projects that were down stay down.
3. `ak home up --no-attach`: the Home session with the main chat resumed, the machine ticker, the web page.

Each run is logged in `_home/logs/boot.log`.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from agentrykit import util

UNIT = "agentrykit-boot.service"
NET_WAIT_SEC = 120


def _home() -> Path:
    from agentrykit import home_tick as HT
    return HT.home_dir()


def was_up(home: Path | None = None) -> list[dict]:
    """[{name, root}] of the projects whose watcher ran at the ticker's last pass (not paused, not missing)."""
    try:
        ov = json.loads(((home or _home()) / "overview.json").read_text())
    except (OSError, ValueError):
        return []
    ps = ov.get("projects", []) if isinstance(ov, dict) else ov
    return [{"name": s.get("name") or s.get("key"), "root": s["root"]} for s in ps
            if isinstance(s, dict) and s.get("watcher") and not s.get("paused") and not s.get("missing")
            and s.get("root")]


def wait_network(seconds: float = NET_WAIT_SEC, *, resolve=socket.getaddrinfo, clock=time.monotonic,
                 sleep=time.sleep) -> bool:
    end = clock() + seconds
    while True:
        try:
            resolve("api.anthropic.com", 443)
            return True
        except OSError:
            if clock() >= end:
                return False
            sleep(2)


def _clean_env() -> dict:
    return {k: v for k, v in os.environ.items() if not k.startswith("AGENTRYKIT_") or k in
            ("AGENTRYKIT_PROFILE", "AGENTRYKIT_REGISTRY", "AGENTRYKIT_ROLES_DIR")}


def _up_project(root: str) -> str:
    r = subprocess.run([sys.executable, "-m", "agentrykit", "up", "--no-attach"], cwd=root, env=_clean_env(),
                       capture_output=True, text=True, timeout=300)
    last = (r.stdout.strip().splitlines() or r.stderr.strip().splitlines() or [""])[-1]
    return f"exit {r.returncode}" + (f": {last[:160]}" if last else "")


def _home_up() -> list[str]:
    from agentrykit import home as H
    return H.up()


def refresh_login() -> str:
    """Look at the login again: after a reboot the machine's files hold what was known before it."""
    from agentrykit import logins
    from agentrykit import profile as P
    try:
        return logins.get().refresh(P.load())
    except Exception as e:  # noqa: BLE001 - never stops a boot
        return f"login: could not check ({e})"


def _settle(dry_run: bool) -> list[str]:
    from agentrykit import logins
    return logins.get().after_boot(dry_run)


def boot(*, dry_run: bool = False, up_project=_up_project, home_up=_home_up, settle=_settle,
         net=wait_network, refresh=refresh_login) -> list[str]:
    projects = was_up()                     # before the ticker's first pass rewrites overview.json
    if dry_run:
        did = [f"would start {p['name']} ({p['root']}): ak up --no-attach" for p in projects]
        did.append("would start Home (main chat resumed) and the machine ticker: ak home up --no-attach")
        return did + settle(True)
    did = [] if net() else ["the network was not up after 2 min; starting anyway"]
    did += [x for x in (refresh(),) if x]                   # the login as it is now, before chats resume on it
    for p in projects:
        try:
            did.append(f"{p['name']}: {up_project(p['root'])}")
        except (OSError, subprocess.SubprocessError) as e:
            did.append(f"{p['name']}: could not start ({e})")
    did += [f"Home: {x}" for x in home_up()]
    did += settle(False)
    return did


def _log(lines: list[str]) -> None:
    f = _home() / "logs" / "boot.log"
    f.parent.mkdir(parents=True, exist_ok=True)
    at = _dt.datetime.now().astimezone().isoformat(timespec="seconds")
    with f.open("a") as fh:
        for line in lines:
            fh.write(f"{at} {line}\n")


def unit_text() -> str:
    kit = Path(__file__).resolve().parent.parent
    return ("[Unit]\nDescription=AgentryKit at login: the projects that were up, Home and the machine ticker\n\n"
            + util.unit_service(f"{sys.executable} -m agentrykit home boot", {"PYTHONPATH": str(kit)})
            + "Type=oneshot\nRemainAfterExit=yes\nTimeoutStartSec=900\n"
            + "\n[Install]\nWantedBy=default.target\n")


def install(dest_dir: Path | None = None, *, run=subprocess.run) -> list[str]:
    if sys.platform == "darwin":
        return ["starting at login needs systemd (Linux); on macOS run `ak home` after you log in"]
    d = dest_dir or util.xdg_config_home() / "systemd" / "user"
    d.mkdir(parents=True, exist_ok=True)
    f = d / UNIT
    f.write_text(unit_text())
    did = [f"wrote {f}"]
    for args in (["daemon-reload"], ["enable", UNIT]):
        r = run(["systemctl", "--user", *args], capture_output=True, text=True)
        did.append(f"systemctl --user {' '.join(args)}: " + ("ok" if r.returncode == 0 else (r.stderr or "").strip()))
    return did


def _cmd(a) -> int:
    if a.install:
        lines = install()
    else:
        lines = boot(dry_run=a.dry_run)
        if not a.dry_run:
            _log(lines)
    print("\n".join(lines))
    return 0


def register_home(hsub) -> None:
    p = hsub.add_parser("boot", help="at login: start the projects that were up at shutdown, Home and the ticker")
    p.add_argument("--dry-run", action="store_true", help="say what it would start, start nothing")
    p.add_argument("--install", action="store_true", help="write and enable the systemd user unit that runs it")
    p.set_defaults(func=_cmd)
