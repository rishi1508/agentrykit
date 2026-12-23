#!/usr/bin/env python3
"""Phone watcher (-132): tells the team when a known phone comes and goes on USB.

Runs `adb track-devices` (the SDK adb; it only listens: it never restarts or kills the adb server, though it
starts one if none runs, like any adb command). Emulators and unknown serials are ignored. Each phone in DEVICES
is watched on its own, and every post names it by its label ("phone unplugged, stop using it" must not
be read as another phone that is still on USB). A phone's state must hold for DEBOUNCE_SEC before it is
announced:
  device        -> Home: "<label> connected"; the projects listed for it: run anything queued for it
  unauthorized  -> Home: <label> wants the USB-debugging Allow tap
  gone/offline  -> Home + those projects: <label> unplugged, stop using it
The last announced state of each phone is kept, so a restart of this service does not repeat a post. Log:
~/.local/state/agentrykit/_home/phone-watch/events.log.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path

ADB = os.path.expanduser(os.environ.get("PHONE_ADB", "~/Android/Sdk/platform-tools/adb"))
AK = os.path.expanduser("~/.local/bin/ak")
DEBOUNCE_SEC = 30
STATE_DIR = Path.home() / ".local/state/agentrykit/_home/phone-watch"


def load_config(path: Path) -> tuple[dict[str, str], dict[str, tuple[str, ...]]]:
    """The phones live in a local file, never in the repo: devices.json in STATE_DIR,
    {"devices": {serial: label}, "projects": {serial: [project, ...]}}. Projects: who is told besides Home (only
    phones whose queued work is theirs). No file: no phones watched."""
    try:
        c = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}, {}
    return dict(c.get("devices") or {}), {k: tuple(v) for k, v in (c.get("projects") or {}).items()}


DEVICES, PROJECTS = load_config(STATE_DIR / "devices.json")   # serial -> label; serial -> projects told

ON, OFF, UNAUTH = "device", "gone", "unauthorized"


def log(line: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "events.log", "a") as fh:
        fh.write(dt.datetime.now().astimezone().isoformat(timespec="seconds") + " " + line + "\n")


def parse(payload: str) -> dict[str, str]:
    """One track-devices update ("serial\\tstate\\n"...) -> {serial: state}, emulators left out."""
    out = {}
    for row in payload.splitlines():
        parts = row.split("\t")
        if len(parts) >= 2 and not parts[0].startswith("emulator-"):
            out[parts[0]] = parts[1]
    return out


def phone_state(devices: dict[str, str], serial: str) -> str:
    s = devices.get(serial)
    return ON if s == "device" else UNAUTH if s == "unauthorized" else OFF


def messages(serial: str, state: str) -> list[tuple[str, str]]:
    """[(target, text)]: target "home" or a project name. Every text names the phone."""
    who = f"{DEVICES.get(serial, 'phone')} ({serial})"
    projects = PROJECTS.get(serial, ())
    if state == ON:
        return [("home", f"{who} connected: it is on USB")] + \
               [(p, f"{who} is on USB: run anything queued for it") for p in projects]
    if state == UNAUTH:
        return [("home", f"{who} is on USB but unauthorized: it wants the USB-debugging Allow tap on the phone")]
    return [("home", f"{who} unplugged, stop using it")] + [(p, f"{who} is unplugged: stop using it")
                                                          for p in projects]


class Debounce:
    """Announce a state only once it has held DEBOUNCE_SEC and differs from the last one announced."""

    def __init__(self, announced: str | None):
        self.announced = announced
        self.seen, self.since = None, 0.0

    def see(self, state: str, now: float) -> None:
        if state != self.seen:
            self.seen, self.since = state, now

    def due(self, now: float) -> str | None:
        if self.seen is not None and self.seen != self.announced and now - self.since >= DEBOUNCE_SEC:
            self.announced = self.seen
            return self.seen
        return None


def send(target: str, text: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTRYKIT_")}
    argv = [AK, "home", "say", text, "--from", "phone-watch"] if target == "home" else \
        [AK, "projects", "say", target, f"[phone-watch] {text}"]
    try:
        r = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)
        log(f"  -> {target}: {(r.stdout or r.stderr).strip().splitlines()[-1:] or ['?']}")
    except (OSError, subprocess.SubprocessError) as e:
        log(f"  -> {target}: failed {type(e).__name__}: {e}")


def load_announced() -> dict[str, str]:
    """{serial: last announced state}. The pre-132 file kept one string, for the first phone in devices.json."""
    try:
        a = json.loads((STATE_DIR / "state.json").read_text()).get("announced")
    except (OSError, ValueError, AttributeError):
        return {}
    if isinstance(a, str):
        return {next(iter(DEVICES)): a} if DEVICES else {}
    return {k: v for k, v in a.items() if isinstance(v, str)} if isinstance(a, dict) else {}


def save_announced(debs: dict[str, Debounce]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_DIR / "state.tmp"
    announced = {s: d.announced for s, d in debs.items() if d.announced is not None}
    tmp.write_text(json.dumps({"announced": announced, "at": time.time()}) + "\n")
    os.replace(tmp, STATE_DIR / "state.json")


def announce(serial: str, state: str, debs: dict[str, Debounce]) -> None:
    log(f"announce {serial} {state}")
    for target, text in messages(serial, state):
        send(target, text)
    save_announced(debs)


def step(debs: dict[str, Debounce], devices: dict[str, str] | None, now: float) -> list[tuple[str, str]]:
    """Feed one adb update (None: no update this tick) to every phone; [(serial, state)] now due."""
    due = []
    for serial, deb in debs.items():
        if devices is not None:
            st = phone_state(devices, serial)
            if st != deb.seen:
                log(f"saw {serial} {st}")
            deb.see(st, now)
        d = deb.due(now)
        if d:
            due.append((serial, d))
    return due


def track(debs: dict[str, Debounce]) -> None:
    """One `adb track-devices` session; returns when adb exits (e.g. its server was restarted by another tool)."""
    p = subprocess.Popen([ADB, "track-devices"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    fd, buf = p.stdout.fileno(), b""
    try:
        while True:
            ready, _, _ = select.select([fd], [], [], 1.0)
            updates = []
            if ready:
                chunk = os.read(fd, 4096)
                if not chunk:
                    return
                buf += chunk
                while len(buf) >= 4:
                    n = int(buf[:4], 16)
                    if len(buf) < 4 + n:
                        break
                    payload, buf = buf[4:4 + n].decode(errors="replace"), buf[4 + n:]
                    updates.append(parse(payload))
            for devices in updates or [None]:
                for serial, state in step(debs, devices, time.time()):
                    announce(serial, state, debs)
    finally:
        if p.poll() is None:
            p.terminate()          # our own client only; the adb server is untouched


def main() -> int:
    if not DEVICES:
        print(f"phone-watch: no phones listed in {STATE_DIR / 'devices.json'} (docs/ADDONS.md)", file=sys.stderr)
        return 0
    if not os.access(ADB, os.X_OK):
        print(f"phone-watch: no adb at {ADB}; set PHONE_ADB", file=sys.stderr)
        return 1
    last = load_announced()
    debs = {s: Debounce(last.get(s)) for s in DEVICES}
    log(f"start (last announced: {last})")
    while True:
        track(debs)
        log("adb track-devices ended; again in 5 s")
        time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
