"""Long runs wait for the night, and nothing runs twice. All off by default; `ak slot day off|on` switches them.

- `[home] day_run_max_min = 8`: by day (`day_run_hours`) `ak slot run` does not start a run that took longer the last
  time, or that states more with --max-hold and has no earlier run. It goes on the night list; the chat gets one line
  (exit 3) and carries on. The watcher works the list off at night, one after the other, through the same queue; the
  result is a note on the ticket. A run that already goes is never stopped for this; how long it took counts next time.
  Exceptions: `ak slot allow T-n --until ... --why ...` (the top chat or the owner), --full-ok "why" (a rollback, a
  repair of something broken live; logged), and what runs inside a merge gate or another slot job.
- `[home] same_commit_once = 1`: test files that were green on this very commit, with nothing unsaved, are not run
  again; the old result is shown (exit 0). Only plain test commands: a script may do more than test. --again runs it.
- `[home] slot_wait_max_min = 60`: a run that waited this long gives its place up (exit 125) and says so,
  unless its project had no turn in that time. Merge gates and the night list keep waiting."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

from agentrykit import nightly
from agentrykit._ccommon import board_note, cfg_get, file_lock, git, load_config, log_event, state_dir

KEYS = {"day_run_max_min": 8, "same_commit_once": 1, "slot_wait_max_min": 60}      # what `ak slot day on` sets
KEEP_SEC = 3 * 86400        # a finished item stays on the list this long
_SECRET = re.compile(r"TOKEN|SECRET|PASS|CREDENTIAL|AUTH|API_?KEY|PRIVATE_?KEY|HEADERS", re.I)
_ENV = re.compile(r"PATH|HOME|LANG|LC_\w+|TZ|USER|SHELL|XDG_RUNTIME_DIR|DBUS_SESSION_BUS_ADDRESS|CI|\w+_HOME|\w+_ROOT|"
                  r"(AGENTRYKIT|AK|ANDROID|GRADLE|JAVA|NODE|VITEST|PLAYWRIGHT|PYTEST)_\w+")
_NOISE = re.compile(r"(AGENTRYKIT|AK|CLAUDE|OTEL|TMUX|GNOME|XDG|DBUS)_|(PWD|OLDPWD|SHLVL|_|TERM|COLUMNS|LINES|TMUX)$")
_NOT_ENV = ("AK_MACHINE_GATE", "AK_GATE", "AK_FULL_OK", "AK_SLOT", "AK_SLOT_KIND", "AK_HEAVY_OK")


def _home(key: str, default=0):
    try:
        from agentrykit import registry
        return registry.home_value(key)
    except Exception:  # noqa: BLE001 - no readable registry: off
        return default


def limit_sec() -> float:
    return float(_home("day_run_max_min") or 0) * 60


def wait_max_sec() -> float | None:
    return float(_home("slot_wait_max_min") or 0) * 60 or None


def hours() -> tuple[int, int]:
    try:
        a, b = str(_home("day_run_hours", "8-22")).split("-")
        return int(a), int(b)
    except ValueError:
        return 8, 22


def is_day(now: _dt.datetime | None = None) -> bool:
    a, b = hours()
    return a <= (now or _dt.datetime.now()).hour < b


# ---------------------------------------------------------------- how long, and on which commit

def key(cmd: list[str]) -> str:
    """A run's name for the next time: its words without folders and bare numbers, scripts and files by name."""
    from agentrykit import slots
    return slots._what(cmd, files=True)


def exact(cmd: list[str], cwd: str, tree: str) -> str:
    """The same command in the same folder of a checkout, whichever checkout, with the same environment (a variable may
    change what a test does)."""
    env = sorted((k, v) for k, v in os.environ.items() if not _NOISE.match(k))
    return hashlib.sha256(json.dumps([cmd, os.path.relpath(cwd, tree), env]).encode()).hexdigest()[:16]


def _plain(label: str, project: str) -> str:
    """A label without its project and ticket ids ("type check T-12" is the same run for every ticket); one that is
    only a ticket keeps it."""
    s = label.removeprefix(f"{project}: ")
    return " ".join(re.sub(r"\b[A-Z][A-Z\d]*-\d+\b", "", s).split())[:90] or s


def _rows(project: str) -> list[dict]:
    from agentrykit import worktime
    return [r for r in worktime.rows(time.time() - 14 * 86400) if r.get("project") == project and r.get("secs")]


def last_secs(project: str, cmd: list[str], label: str) -> float | None:
    """How long this run took the last time; None = it has not run. A red one that ended sooner than the limit says
    nothing about the length (it stopped at the fault), unless there is no other."""
    from agentrykit import slots
    named = nightly.is_named_tests(cmd)         # its test files name it; any other command needs the same label too
    k, what, lab = key(cmd), f"{project}: {slots._what(cmd, files=named)}", _plain(label, project)
    alone = lab if not re.fullmatch(r"[A-Z][A-Z\d]*-\d+", lab) else ""        # older records may lack the command
    mine = [r for r in _rows(project) if (r["key"] == k if r.get("key") else r.get("what") == what or not r.get("what") and alone)
            and (named and (r.get("key") or r.get("what")) or _plain(str(r.get("label", "")), project) == lab)]
    good = [r for r in mine if r.get("rc") == 0 or r["secs"] > limit_sec()]
    return float((good or mine)[-1]["secs"]) if mine else None


def tree_state(cwd: str) -> dict:
    """{commit, unsaved}: the checkout a run tests, for the record. Empty outside a repository."""
    try:
        commit = git("rev-parse", "HEAD", cwd=cwd, check=False).strip()
        if not re.fullmatch(r"[0-9a-f]{40,64}", commit):
            return {}
        return {"commit": commit, "unsaved": len(git("status", "--porcelain", cwd=cwd, check=False).splitlines())}
    except Exception:  # noqa: BLE001 - the run matters, its record does not
        return {}


def _only_tests(cmd: list[str]) -> bool:
    """`cmd` is one test runner started directly, so its result is all it leaves: no script, no shell line, no build."""
    from agentrykit import guard as G
    argv = G._trusted_unwrap(list(cmd))
    for _ in range(3):
        name = os.path.basename(argv[0]) if argv else ""
        if name in ("npx", "bunx", "uvx"):
            argv = G._skip_opts(argv[1:], G._RUN_VALUE)
        elif re.fullmatch(r"python[\d.]*", name):
            argv = G._heavy_python(argv[1:])
    name, args = (os.path.basename(argv[0]), argv[1:]) if argv else ("", [])
    if any(a.split("=", 1)[0] in ("-u", "--update", "--update-snapshots", "--rerun", "--rerun-tasks", "--outputFile", "--junitxml",
                                  "--output") for a in args):
        return False
    if name in ("gradle", "gradlew"):
        tasks, skip = [], False
        for a in args:
            if skip:
                skip = False
            elif a in ("--tests", "-p", "-x", "--project-dir", "--max-workers"):
                skip = True
            elif not a.startswith("-"):
                tasks.append(a)
        return bool(tasks) and all(re.fullmatch(r"(:\w[\w-]*)*:?test([A-Z]\w*)?", t) for t in tasks)
    if name == "vitest":
        return args[:1] == ["run"]
    return name in ("pytest", "py.test", "jest")


def green_before(project: str, cmd: list[str], cwd: str, tree: str) -> str:
    """The old result, when this very command was green on this very commit and nothing is unsaved ("" = run it)."""
    if not _home("same_commit_once") or os.environ.get("AK_GATE") or not _only_tests(cmd):
        return ""
    now = tree_state(cwd)
    if not now or now["unsaved"]:
        return ""
    x = exact(cmd, cwd, tree)
    same = [r for r in _rows(project) if r.get("exact") == x and r.get("commit") == now["commit"] and r.get("unsaved") == 0]
    if not same or same[-1].get("rc") != 0:
        return ""
    r = same[-1]
    return (f"already green on this commit ({now['commit'][:9]}) at {time.strftime('%d %b %H:%M', time.localtime(r['at']))}, "
            f"it took {_mins(r['secs'])}")


def _mins(secs: float) -> str:
    return f"{secs / 60:.0f} min" if secs >= 90 else f"{secs:.0f} s"


# ---------------------------------------------------------------- exceptions

def _dir() -> Path:
    from agentrykit import util
    d = util.xdg_state_home() / util.APP / "_home"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load(name: str, empty):
    try:
        d = json.loads((_dir() / name).read_text())
        return d if isinstance(d, type(empty)) else empty
    except (OSError, ValueError):
        return empty


def _save(name: str, d) -> None:
    from agentrykit import util
    util.atomic_write(_dir() / name, json.dumps(d, indent=1), mode=0o600)


def allowed(project: str, tickets: list[str], text: str, now: float | None = None, secs: float = 0) -> str:
    """The exception that lets this run of `secs` start by day ("" = none). One for the whole project goes before those
    of its tickets."""
    now = time.time() if now is None else now
    for a in sorted(_load("day-allow.json", []), key=lambda a: a.get("ticket") != "project"):
        if a.get("project") == project and a.get("ticket") in ("project", *tickets) and now < float(a.get("until") or 0) \
                and (not a.get("only") or any(w.lower() in text.lower() for w in a["only"])):
            return "" if secs > float(a.get("max_min") or 1e9) * 60 else f"{a['ticket']}: {a.get('why', '')}"
    return ""


def tickets_in(cfg: dict, label: str) -> list[str]:
    from agentrykit.board import norm_id, ticket_key
    named = re.findall(rf"\b(?:T|{re.escape(ticket_key(cfg))})-\d+\b", label)
    return [norm_id(t) for t in [os.environ.get("AGENTRYKIT_TICKET", ""), *named] if t]


# ---------------------------------------------------------------- the night list

def night_item() -> bool:
    """This run was started from the night list."""
    return bool(os.environ.get("AK_NIGHT_LIST"))


def day_began() -> bool:
    """A run from the night list whose turn came only now, by day: it waits for the next night."""
    return night_item() and bool(limit_sec()) and is_day()


def before(root: Path, cfg: dict, kind: str, cmd: list[str], *, label: str, stated: float | None, ok: str, again: bool,
           argv: list[str]) -> int | None:
    """`ak slot run` asks here first: an exit code when the run does not start now (said in one line), else None."""
    from agentrykit import slots
    if kind == "gate" or os.environ.get("AK_GATE") or slots.in_turn():
        return None
    project = cfg_get(cfg, "project.name", "") or root.name
    if not again and (old := green_before(project, cmd, os.getcwd(), slots._tree())):
        print(f"ak slot: not run again: {old}. To run it all the same: --again")
        return 0
    if night_item() or not (why := too_long(root, cfg, cmd, label, stated)):
        return None
    if ok:
        log_event(root, "day_run_allowed", why=ok, label=label[:200])
        return None
    n, problem = put(root, cfg, _outer(argv), cmd=cmd, label=label, why=why)
    a, b = hours()
    if problem:
        print(f"ak slot: not run: {why}; by day ({a:02d}:00 to {b:02d}:00) only runs up to {limit_sec() / 60:g} min start. It could not go "
              f"on the night list: {problem}", file=sys.stderr)
        return 3
    ticket = (tickets_in(cfg, label) or [""])[0]
    print(f"ak slot: not run now: {why}; by day ({a:02d}:00 to {b:02d}:00) only runs up to {limit_sec() / 60:g} min start. It is number {n} on "
          f"the night list, the result comes {'as a note on ' + ticket if ticket else 'with `ak slot night`'}. Leave its checkout in place and go on "
          "with your next piece", file=sys.stderr)
    return 3


def too_long(root: Path, cfg: dict, cmd: list[str], label: str, stated: float | None) -> str:
    """Why this run waits for the night ("" = it may start now)."""
    most = limit_sec()
    if not most or not is_day():
        return ""
    project = cfg_get(cfg, "project.name", "") or root.name
    last = last_secs(project, cmd, label)
    if last is not None and last > most:
        why = f"it took {_mins(last)} the last time"
    elif last is None and stated and stated > most:
        why = f"it states {_mins(stated)} (--max-hold) and has no earlier run; if it is short, say --max-hold {most / 60:g}"
    else:
        return ""
    if ok := allowed(project, tickets_in(cfg, label), f"{label} {shlex.join(cmd)}", secs=last or stated or 0):
        log_event(root, "day_run_allowed", why=ok, label=label[:200])
        return ""
    return why


def _outer(argv: list[str]) -> list[str]:
    """The command to start again at night: a wrapper that was given our own `... slot run ...` as its arguments (a
    lock or a check of the project's own around it), else `argv`."""
    from agentrykit import procfs
    best, pid, above = argv, os.getppid(), procfs.parents()
    for _ in range(4):
        try:
            up = [a.decode(errors="replace") for a in procfs.read(pid, "cmdline").split(b"\0")[:-1]]
        except OSError:         # gone
            break
        pid = above.get(pid, 0)
        if not any(a == "slot" and b == "run" for a, b in zip(up, up[1:])):
            break
        if os.path.basename(up[0]) not in ("timeout", "nohup", "setsid", "nice", "env"):    # a time limit is for the chat's wait
            best = up
    return best


def put(root: Path, cfg: dict, argv: list[str], *, cmd: list[str], label: str, why: str) -> tuple[int, str]:
    """(place on the night list, problem). The same run of the same ticket takes its old place."""
    from agentrykit import slots
    text = shlex.join(argv)
    if re.search(r"(?i)\b\w*(token|secret|passw(or)?d|api_?key)\w*=\S", text):
        return 0, "its command holds a password or key, which the list must not store"
    project = cfg_get(cfg, "project.name", "") or root.name
    tickets = tickets_in(cfg, label)
    env = {k: v for k, v in os.environ.items() if _ENV.fullmatch(k) and not _SECRET.search(k) and k not in _NOT_ENV}
    item = {"root": str(Path(root).resolve()), "project": project, "argv": argv, "cwd": os.getcwd(), "env": env, "label": label[:200], "key": key(cmd),
            "ticket": tickets[0] if tickets else "", "why": why, "at": time.time(), "state": "waiting",
            **tree_state(slots._tree())}
    with file_lock(_dir() / "night-list.lock"):
        d = [i for i in _load("night-list.json", []) if i["state"] in ("waiting", "running") or time.time() - i.get("ended", 0) < KEEP_SEC]
        same = next((i for i in d if i["state"] == "waiting" and all(i.get(k) == item[k] for k in ("project", "label", "key", "ticket"))), None)
        item["id"] = same["id"] if same else max((i["id"] for i in d), default=0) + 1
        if same:
            d[d.index(same)] = item
        else:
            d.append(item)
        _save("night-list.json", d)
    log_event(root, "night_list", id=item["id"], label=item["label"], why=why)
    return sum(i["state"] == "waiting" and i["id"] <= item["id"] for i in d), ""


def _change(item_id: int, **kw) -> None:
    with file_lock(_dir() / "night-list.lock"):
        d = _load("night-list.json", [])
        for i in d:
            if i["id"] == item_id:
                i.update(kw)
        _save("night-list.json", d)


def _next(root: Path) -> dict | None:
    mine = [i for i in _load("night-list.json", []) if i["root"] == str(Path(root).resolve()) and i["state"] == "waiting"]
    return min(mine, key=lambda i: (int(i.get("tries") or 0), i["id"]), default=None)


def _closed(root: Path, ticket: str) -> bool:
    try:
        from agentrykit.board import board_for
        return bool(ticket) and board_for(root).get(ticket)["status"] == "done"
    except Exception:  # noqa: BLE001 - not on the board: run it
        return False


def _paused(root: Path, cfg: dict) -> bool:
    """The project's own run goes first: commands.night_list_pause names a file that exists."""
    f = str(cfg_get(cfg, "commands.night_list_pause", "") or "")
    return bool(f) and (Path(root) / os.path.expanduser(f)).exists()


def night_once(root: Path, cfg: dict) -> None:
    """The watcher's duty: at night, one runner per project works its list off."""
    if is_day() or not _next(root) or _paused(root, cfg):
        return
    try:
        with file_lock(state_dir(root) / "night-list.lock", blocking=False):
            pass
    except BlockingIOError:
        return
    out = state_dir(root) / "logs" / "night-list.out"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("a") as fh:
        subprocess.Popen([sys.executable, "-m", "agentrykit.dayrules", str(root)], cwd=root, stdin=subprocess.DEVNULL, stdout=fh, stderr=fh,
                         env=dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent.parent)), start_new_session=True)


def work(root: Path) -> None:
    """Run this project's items one after the other until the list is empty or the day begins."""
    did = []
    try:
        with file_lock(state_dir(root) / "night-list.lock", blocking=False):
            for i in _load("night-list.json", []):      # a runner that died left it so: once more, then it is given up
                if i["root"] == str(Path(root).resolve()) and i["state"] == "running":
                    _change(i["id"], state="waiting" if i.get("tries", 0) < 2 else "failed", ended=time.time())
            while not is_day() and not _paused(root, load_config(root)) and (i := _next(root)):
                did.append(_one(root, i))
    except BlockingIOError:
        return
    did = [x for x in did if x]
    if did:
        red = [x for x in did if not x.endswith("green")]
        _post(root, f"Night list: {len(did)} long run(s) of yesterday done, {len(red)} not green. " + "; ".join(red or did)[:900])


def _one(root: Path, i: dict) -> str:
    if _closed(root, i["ticket"]):
        _change(i["id"], state="dropped", ended=time.time(), result="its ticket is done")
        return ""
    log = state_dir(root) / "logs" / f"night-{i['id']}-{time.strftime('%Y%m%d-%H%M%S')}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    _change(i["id"], state="running", tries=int(i.get("tries") or 0) + 1, log=str(log))
    t0, now = time.time(), {}
    if not os.path.isdir(i["cwd"]):
        rc, said = None, "could not run: its folder is gone"
    else:
        now = tree_state(i["cwd"])
        with log.open("w") as fh:
            try:
                rc = subprocess.run(i["argv"], cwd=i["cwd"], env={**i["env"], "AK_NIGHT_LIST": str(i["id"])}, stdin=subprocess.DEVNULL,
                                    stdout=fh, stderr=subprocess.STDOUT).returncode
                said = "green" if rc == 0 else "not run, see its log" if rc in (3, 125) else f"exit {rc}"
            except OSError as e:
                rc, said = None, f"could not run: {e}"
    if rc == 3 and is_day():        # the day began while it waited in the queue
        _change(i["id"], state="waiting", tries=int(i.get("tries") or 0))
        return ""
    on = f" on {now['commit'][:9]}{' with unsaved changes' if now.get('unsaved') else ''}" if now.get("commit") else ""
    _change(i["id"], state="done" if rc == 0 else "failed", rc=rc, ended=time.time(), secs=round(time.time() - t0), result=said)
    board_note(root, i["ticket"], f"night list: {i['label'][:80]}: {said}{on}, {_mins(time.time() - t0)}. Log: {log}")
    return f"{i['label'][:60]}: {said}"


def _post(root: Path, body: str) -> None:
    try:
        from agentrykit import channel as CH
        from agentrykit import roles as R
        cfg = load_config(root)
        if CH.enabled(cfg):
            CH.post(root, body, sender="ak night list", to=[R.top_role(cfg)])
    except Exception:  # noqa: BLE001 - the notes on the tickets and `ak slot night` still show it
        pass


# ---------------------------------------------------------------- commands

def _cmd_night(a) -> int:
    d = _load("night-list.json", [])
    if a.rm:
        if not any(i["id"] == a.rm and i["state"] == "waiting" for i in d):
            print(f"ak slot night: {a.rm} does not wait on the list", file=sys.stderr)
            return 2
        _change(a.rm, state="dropped", ended=time.time(), result="taken off by hand")
        print(f"{a.rm}: taken off the night list")
        return 0
    for i in d:
        print(f"{i['id']:3} {i['state']:8} {i['project']}: {i['label'][:70]}  ({i.get('result') or i['why']})")
    if not d:
        print("the night list is empty")
    return 0


def _cmd_allow(a) -> int:
    from agentrykit import owner
    from agentrykit import roles as R
    from agentrykit._ccommon import repo_root
    from agentrykit.board import norm_id
    d = [x for x in _load("day-allow.json", []) if float(x.get("until") or 0) > time.time()]
    if not a.ticket:
        for x in d:
            print(f"{x['project']} {x['ticket']} until {time.strftime('%d %b %H:%M', time.localtime(x['until']))}: {x['why']}"
                  + (f" (only: {', '.join(x['only'])})" if x.get("only") else ""))
        return 0
    root = repo_root()
    cfg = load_config(root)
    role = owner.chat_role()
    if role and role not in ("main", R.top_role(cfg)):
        print("ak slot allow: an exception is given by the top chat or the owner; ask there", file=sys.stderr)
        return 2
    project, ticket = cfg_get(cfg, "project.name", "") or root.name, a.ticket if a.ticket == "project" else norm_id(a.ticket)
    if ticket == "project" and not a.off and not a.max_min:
        print("ak slot allow project: say up to how long: --max-min 20", file=sys.stderr)
        return 2
    until = 0.0
    if not a.off:
        try:
            until = time.mktime(time.strptime(a.until, "%Y-%m-%d %H:%M"))
        except ValueError:
            until = 0.0
        if until <= time.time() or not a.why:
            print('ak slot allow: give --until "YYYY-MM-DD HH:MM" (in the future) and --why', file=sys.stderr)
            return 2
    with file_lock(_dir() / "day-allow.lock"):
        d = [x for x in d if (x["project"], x["ticket"]) != (project, ticket)]
        if until:
            d.append({"project": project, "ticket": ticket, "until": until, "why": a.why, "only": a.only or [], "max_min": a.max_min})
        _save("day-allow.json", d)
    log_event(root, "day_run_allow", ticket=ticket, until=a.until, why=a.why, only=a.only or [], off=a.off)
    print(f"{project} {ticket}: " + (f"{f'runs up to {a.max_min:g} min' if a.max_min else 'long runs'} may start by day until {a.until}" if until else "no exception any more"))
    return 0


def _cmd_first(a) -> int:
    from agentrykit import owner, slots, util
    from agentrykit import roles as R
    from agentrykit._ccommon import repo_root
    f = slots.machine_dir() / "first.json"
    if not (a.before or a.off):
        try:
            d = json.loads(f.read_text())
            on = d["until"] > time.time()
        except (OSError, ValueError, KeyError, TypeError):
            on = False
        print(f"{d['project']} before {', '.join(d['before'])} until {time.strftime('%d %b %H:%M', time.localtime(d['until']))}: {d['why']}"
              if on else "no project goes first")
        return 0
    root = repo_root()
    cfg = load_config(root)
    role = owner.chat_role()
    if role and role not in ("main", R.top_role(cfg)):
        print("ak slot first: the top chat or the owner says which project goes first; ask there", file=sys.stderr)
        return 2
    project = cfg_get(cfg, "project.name", "") or root.name
    if a.off:
        f.unlink(missing_ok=True)
        print("no project goes first")
    else:
        try:
            until = time.mktime(time.strptime(a.until, "%Y-%m-%d %H:%M"))
        except ValueError:
            until = 0.0
        if until <= time.time() or not a.why:
            print('ak slot first: give --until "YYYY-MM-DD HH:MM" (in the future) and --why', file=sys.stderr)
            return 2
        util.atomic_write(f, json.dumps({"project": project, "before": a.before, "until": until, "why": a.why}), mode=0o600)
        print(f"{project}: its waiting runs go before those of {', '.join(a.before)} until {a.until}")
    log_event(root, "slot_first", project=project, before=a.before or [], until=a.until, why=a.why, off=a.off)
    return 0


def _cmd_day(a) -> int:
    from agentrykit import registry
    if a.what:
        for k, v in KEYS.items():
            registry.set_home(k, str(v if a.what == "on" else 0))
    m, w = limit_sec() / 60, (wait_max_sec() or 0) / 60
    h = hours()
    print(f"long runs by day ({h[0]:02d}:00 to {h[1]:02d}:00): " + (f"over {m:g} min go on the night list" if m else "start as they come (off)"))
    print("same commit already green: " + ("not run again" if _home("same_commit_once") else "runs again (off)"))
    print("waiting for a slot: " + (f"given up after {w:g} min" if w else "without an end (off)"))
    return 0


def register(ss) -> None:
    n = ss.add_parser("night", help="the night list: long runs that did not start by day ([home] day_run_max_min)")
    n.add_argument("--rm", type=int, metavar="N", help="take a waiting run off the list")
    n.set_defaults(func=_cmd_night)
    al = ss.add_parser("allow", help="let a ticket's long runs start by day until a time (no ticket: list the exceptions)")
    al.add_argument("ticket", nargs="?", default="", help="T-n, or `project` for all its runs (with --max-min)")
    al.add_argument("--max-min", type=float, default=0, metavar="N", help="only runs up to N minutes")
    al.add_argument("--until", default="", metavar='"YYYY-MM-DD HH:MM"')
    al.add_argument("--why", default="", help="whose word, and for what (kept and logged)")
    al.add_argument("--only", nargs="+", metavar="WORD", help="only runs with one of these words in label or command")
    al.add_argument("--off", action="store_true", help="end the exception now")
    al.set_defaults(func=_cmd_allow)
    fi = ss.add_parser("first", help="this project's waiting runs go before another project's until a time (nothing: show it)")
    fi.add_argument("--before", nargs="+", metavar="PROJECT", help="the projects that wait; their runs with --full-ok do not")
    fi.add_argument("--until", default="", metavar='"YYYY-MM-DD HH:MM"')
    fi.add_argument("--why", default="", help="whose word, and for what (kept and logged)")
    fi.add_argument("--off", action="store_true", help="end it now")
    fi.set_defaults(func=_cmd_first)
    dy = ss.add_parser("day", help="switch the three day rules off or on for the whole machine (nothing: show them)")
    dy.add_argument("what", nargs="?", choices=("on", "off"))
    dy.set_defaults(func=_cmd_day)


if __name__ == "__main__":
    work(Path(sys.argv[1]))
