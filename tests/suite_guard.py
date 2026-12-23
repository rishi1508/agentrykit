"""Keeps every test off the real machine: the person's tmux server, kit state and settings, and Claude chats.

A plugin of its own, not conftest: pytest applies a conftest's fixtures only to tests below its folder, so test
files kept elsewhere and run with `-p conftest` would get none of them.
tests/conftest.py loads this one; from anywhere else, `-p suite_guard` with this folder on PYTHONPATH.
Three layers: a safe environment for the whole process (set on import, before any test module loads), the fixtures
below (each test its own), and a tripwire that refuses a reach for the real machine and fails that test by name.

The suite must leave nothing running: a test that starts a ticker, watcher or web page stops it itself.

Background processes the kit starts get their own session, so they outlive the test run (and its temp dirs)
unless stopped. They stay children of this process until it exits, which is how they are found here."""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from registry_guard import REAL_REGISTRY, TEMP_ROWS_AT_START, temp_rows

# ------------------------------------------------------------------ the real machine, read before the env changes
_REAL_ENV = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE", "TMUX_TMPDIR")}
_CHAT_ENV = ("TMUX", "TMUX_PANE", "CLAUDE_CONFIG_DIR", "AGENTRYKIT_ROOT", "AGENTRYKIT_STATE_DIR", "AGENTRYKIT_STATE",
             "AGENTRYKIT_HOME", "AGENTRYKIT_ACCOUNT", "AGENTRYKIT_REGISTRY", "AGENTRYKIT_PROFILE")


def _tmux_socket(env, args=()) -> str:
    """The server socket `tmux *args` would use under `env`: -S, else -L, else $TMUX's, else TMUX_TMPDIR's default."""
    args, name = [str(a) for a in args], ""
    for flag, val in zip(args, args[1:]):
        if flag == "-S":
            return os.path.realpath(val)
        if flag == "-L":
            name = val
    if not name and env.get("TMUX"):
        return os.path.realpath(env["TMUX"].split(",")[0])
    return os.path.realpath(f"{env.get('TMUX_TMPDIR') or '/tmp'}/tmux-{os.getuid()}/{name or 'default'}")


def _real_dirs() -> tuple[str, ...]:
    """Folders no test may write in: the kit's state and settings, and the ~/.claude* folders."""
    home = Path.home()
    out = [Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state") / "agentrykit",
           Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "agentrykit", *home.glob(".claude*")]
    out += [Path(os.environ[k]) for k in ("AGENTRYKIT_HOME", "AGENTRYKIT_STATE_DIR") if os.environ.get(k)]
    return tuple(sorted({os.path.realpath(p) for p in out}))


REAL_SOCKETS = {_tmux_socket({}), _tmux_socket(os.environ), _tmux_socket({**os.environ, "TMUX": ""})}
REAL_DIRS = _real_dirs()
CHECKOUT = os.path.realpath(Path(__file__).parent.parent)     # may lie in the state folder: a merge train's train-wt


# ------------------------------------------------------------------ layer 1: a safe environment for the process
def _temp_dirs() -> None:
    """macOS keeps temp files behind a link (/var -> /private/var), in a path too long for a tmux socket: use the
    real /tmp there, as on Linux. And a background `git maintenance` may still write while a repo is removed."""
    if sys.platform == "darwin":
        os.environ["TMPDIR"] = tempfile.tempdir = os.path.realpath("/tmp")
    tempfile.TemporaryDirectory.__init__.__defaults__ = (None, None, None, True)        # ignore_cleanup_errors


_temp_dirs()


def _safe_env() -> None:
    """Holds for what no per-test fixture covers: module level, setUpClass, a test run without the fixtures."""
    d, pid = tempfile.mkdtemp(prefix="akt-", dir="/tmp"), os.getpid()      # short: a socket path over 107 bytes fails
    for k in _CHAT_ENV:
        os.environ.pop(k, None)
    os.environ.update(TMUX_TMPDIR=d, XDG_STATE_HOME=f"{d}/state", XDG_CONFIG_HOME=f"{d}/config",
                      XDG_DATA_HOME=f"{d}/data")

    def clean():
        if os.getpid() == pid:                  # not in a fork
            subprocess.run(["tmux", "-S", f"{d}/tmux-{os.getuid()}/default", "kill-server"], capture_output=True)
            shutil.rmtree(d, ignore_errors=True)
    atexit.register(clean)


_safe_env()


# ------------------------------------------------------------------ layer 3: the tripwire
REACHED: list[str] = []        # each reach for the real machine, refused; kept because the kit may swallow the error
_WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_PATHS = {"os.remove": 1, "os.rename": 2, "os.mkdir": 1, "os.rmdir": 1, "os.chmod": 1, "os.truncate": 1,
          "os.link": 2, "os.symlink": 2}        # audit event -> how many of its first arguments are paths


class RealMachine(RuntimeError):
    """A test reached for the person's own tmux server, kit files or chats."""


def _in_real_dir(path) -> bool:
    if not isinstance(path, (str, bytes, os.PathLike)):
        return False                                            # an open file descriptor
    p = os.path.abspath(os.fsdecode(path))
    p = os.path.join(os.path.realpath(os.path.dirname(p)), os.path.basename(p))
    if p == CHECKOUT or p.startswith(CHECKOUT + "/"):
        return False
    return any(p == d or p.startswith(d + "/") for d in REAL_DIRS)


def _tmux_reach(exe, args, env) -> str:
    """Why this process start is a reach for the real tmux server ("" = it is not). Listing sessions is let through:
    the leak check below reads them. A fake `tmux` from a temp folder has no server."""
    argv = [os.fsdecode(a) for a in args] if isinstance(args, (list, tuple)) else []
    if not argv or os.path.basename(argv[0]) != "tmux" or "list-sessions" in argv:
        return ""
    env = os.environ if env is None else env
    found = shutil.which(argv[0], path=env.get("PATH")) or ""
    if os.path.realpath(found).startswith(os.path.realpath(tempfile.gettempdir()) + "/"):
        return ""
    return f"tmux {' '.join(argv[1:4])}" if _tmux_socket(env, argv[1:]) in REAL_SOCKETS else ""


def _tripwire(event: str, args: tuple) -> None:
    what = ""
    if event == "open":
        path, _, flags = args
        if isinstance(flags, int) and flags & _WRITES and _in_real_dir(path):
            what = f"write {os.fsdecode(path)}"
    elif event in _PATHS:
        hit = [p for p in args[:_PATHS[event]] if _in_real_dir(p)]
        what = f"{event} {os.fsdecode(hit[0])}" if hit else ""
    elif event == "subprocess.Popen":
        exe, argv, _, env = args
        what = _tmux_reach(exe, argv, env)
    elif event == "socket.connect":
        to = args[1]
        if isinstance(to, (str, bytes)) and "/cc-socks/" in os.fsdecode(to) and os.fsdecode(to).startswith("/run/"):
            what = f"message a real Claude chat over {os.fsdecode(to)}"
    if what:
        REACHED.append(what)
        raise RealMachine(f"a test reached for the real machine: {what}")


sys.addaudithook(_tripwire)


@pytest.fixture(autouse=True)
def _never_the_real_machine(request):
    seen = len(REACHED)
    yield
    if new := REACHED[seen:]:
        pytest.fail(f"{request.node.nodeid} reached for the real machine (refused): {new}", pytrace=False)


def pytest_sessionfinish(session, exitstatus):
    """A reach outside any test (a module's top level, setUpClass) fails the run too."""
    if REACHED and exitstatus == 0:
        print(f"\nreached for the real machine (refused): {REACHED}", file=sys.stderr)
        session.exitstatus = 1


# send_line's pauses between typing and Enter (watcher.send_line) are real seconds; the suite needs none
os.environ.setdefault("AGENTRYKIT_SEND_PAUSE", "0")
os.environ.setdefault("AGENTRYKIT_SEND_CHECK", "0")
os.environ.setdefault("AGENTRYKIT_QUIET_GAP", "0")      # the two looks at an empty input line
# a cockpit opened in a test never starts a real background watcher (tests that want one start it)
os.environ.setdefault("AGENTRYKIT_NO_AUTOWATCH", "1")
# the suite tests the kit alone, without the add-on folder a profile may name (agentrykit/logins.py)
os.environ.setdefault("AGENTRYKIT_ADDON", "")




def kit_children(parent: int | None = None) -> list[tuple[int, str]]:
    """(pid, command line) of every live child of `parent` (default: this process) that runs the kit."""
    parent = parent or os.getpid()
    out = []
    for listing in Path(f"/proc/{parent}/task").glob("*/children"):      # Linux only; elsewhere finds nothing
        try:
            pids = listing.read_text().split()
        except OSError:
            continue
        for pid in pids:
            try:
                state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
                cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            if state != "Z" and "agentrykit" in cmd:
                out.append((int(pid), cmd.strip()))
    return sorted(out)


@pytest.fixture(autouse=True)
def _no_leaked_kit_process(request):
    before = {pid for pid, _ in kit_children()}
    yield
    end = time.monotonic() + 3.0      # a stopped ticker clears its pid file a moment before it exits
    while (leaked := [(pid, cmd) for pid, cmd in kit_children() if pid not in before]) and time.monotonic() < end:
        time.sleep(0.05)
    if leaked:
        pytest.fail(f"{request.node.nodeid} left kit processes running (stop what you start): {leaked}",
                    pytrace=False)


@pytest.fixture(autouse=True)
def _sandbox_user_dirs(tmp_path, monkeypatch):
    """No test may touch the real ~/.local/state or ~/.config (registry, profile, project state): each test
    gets its own empty pair, so a test that forgets to isolate itself cannot reach the machine or the next test."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "user-state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "user-data"))   # gate-versions, plugins
    for k in ("AGENTRYKIT_REGISTRY", "AGENTRYKIT_PROFILE"):     # set by `ak home` for its chats: they win over XDG
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AGENTRYKIT_NO_BROWSER", "1")      # `ak home` opens the page: never from a test
    # the same on every machine: no OS sandbox unless a test says so (tests/test_contained.py)
    from agentrykit import contained
    monkeypatch.setattr(contained, "unavailable", lambda: "no OS sandbox in the test suite")


@pytest.fixture(autouse=True)
def _real_registry_untouched(request):
    """The guard: a test that registers a temp folder in the real machine registry fails, by name."""
    yield
    leaked = temp_rows(REAL_REGISTRY) - TEMP_ROWS_AT_START
    if leaked:
        pytest.fail(f"{request.node.nodeid} registered temp projects in the real registry {REAL_REGISTRY}: "
                    f"{sorted(leaked)} (remove them with `ak projects remove <key>`)", pytrace=False)


@pytest.fixture(autouse=True)
def _run_as_the_owner(monkeypatch):
    """The suite is often run by a chat (a gate, an agent): its variables and its process tree would make every
    command think a chat runs it (agentrykit/owner.py). Tests start as the owner; a test that wants a chat sets
    the variables itself or patches owner.ancestor_role."""
    from agentrykit import owner
    # the chat's project variables too: inherited, they point tests at the live project's state
    for k in owner.AGENT_ENV + ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_AGENT",
                                "AGENTRYKIT_STATE_DIR", "AGENTRYKIT_ROOT", "AGENTRYKIT_ACCOUNT", "AGENTRYKIT_HOME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(owner, "ancestor_role", lambda: None)


# ------------------------------------------------------------------ isolation
def _real_kit_sessions() -> set[str]:
    """The kit sessions on the person's own (default) tmux server that a test could have made: read-only,
    `tmux ls`. Only those started in a temp folder count (every kit session is made with `-c <root>`, and a
    test's root is temp); a real project opened by the person or another chat mid-run is not the suite's."""
    r = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}\t#{session_path}"], env=_REAL_ENV,
                       capture_output=True, text=True)
    temp = tempfile.gettempdir().rstrip("/") + "/"      # at call time: a test may move TMPDIR
    out = set()
    for line in r.stdout.splitlines():
        name, _, path = line.partition("\t")
        if name.startswith("agentrykit-") and (path.rstrip("/") + "/").startswith(temp):
            out.add(name)
    return out


def _real_claude_files() -> dict[str, float]:
    """mtime of what the kit could write in the person's real ~/.claude* folders."""
    out = {}
    for d in Path.home().glob(".claude*"):
        for f in (d / "settings.json", d / "CLAUDE.md"):
            try:
                out[str(f)] = f.stat().st_mtime
            except OSError:
                pass
    return out


def _test_marks(f: str) -> bool:
    """A changed real file is the suite's doing only when it now names a test's temp folder (the person's
    own chats write these files too, at any time)."""
    try:
        text = Path(f).read_text(errors="replace")
    except OSError:
        return False
    return "/tmp/akt-" in text or "/pytest-of-" in text


_CLAUDE_AT_START = _real_claude_files()


@pytest.fixture(autouse=True)
def _private_tmux_and_no_real_account(request, monkeypatch):
    """Every test runs on its own tmux server (a short private socket folder, so even a test that forgets to
    isolate itself never reaches the default server and the cockpits on it) with no chat's variables. After the
    test it fails, by name, if a kit session appeared on the real server or a real ~/.claude* file changed."""
    d = tempfile.mkdtemp(prefix="akt-", dir="/tmp")      # short: a socket path over 107 bytes fails
    for k in ("TMUX", "TMUX_PANE", "CLAUDE_CONFIG_DIR", "AGENTRYKIT_ROOT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", d)
    # the watcher's and Home's background usage reader never opens a real `claude` in a test
    from agentrykit import usagewatch as _UW
    monkeypatch.setattr(_UW, "_reader", lambda account, cwd: {"error": "no /usage probe in tests"})
    before = _real_kit_sessions()      # per test: one leak fails its own test, not every later one
    yield
    subprocess.run(["tmux", "-u", "-S", f"{d}/tmux-{os.getuid()}/default", "kill-server"], env=_REAL_ENV,  # ours only
                   capture_output=True)
    shutil.rmtree(d, ignore_errors=True)
    new = _real_kit_sessions() - before
    changed = [f for f, t in _real_claude_files().items() if _CLAUDE_AT_START.get(f, t) != t and _test_marks(f)]
    if new or changed:
        pytest.fail(f"{request.node.nodeid} reached the real machine: tmux sessions {sorted(new)}, "
                    f"Claude files {changed}", pytrace=False)
