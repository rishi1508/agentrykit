"""Shared helpers: project paths, XDG state, atomic writes, file locks, running commands.

Owner: A. Others may add small functions here, each with a test in tests/test_util.py.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

KIT_DIR = ".agentrykit"          # per-project, local to this laptop (never committed; AGENTRYKIT.md is shared)
CONFIG_NAME = "config.toml"
APP = "agentrykit"


# ---------- paths ----------

def find_project_root(start: str | os.PathLike | None = None) -> Path | None:
    """Nearest ancestor holding .agentrykit/config.toml; failing that, the git top level; else None."""
    here = Path(start or Path.cwd()).resolve()
    for d in (here, *here.parents):
        if (d / KIT_DIR / CONFIG_NAME).is_file():
            return d
    top = git_toplevel(here)
    return Path(top) if top else None


def project_root(start: str | os.PathLike | None = None) -> Path:
    """The project's main checkout, the same from every worktree of it.

    Order: $AGENTRYKIT_ROOT, the parent of git's common dir, the nearest dir holding .agentrykit/, the cwd.
    """
    env = os.environ.get("AGENTRYKIT_ROOT")
    if env:
        return Path(env).resolve()
    here = Path(start or Path.cwd()).resolve()
    main = git_common_root(here)
    if main:
        return main.resolve()
    for d in (here, *here.parents):
        if (d / KIT_DIR).is_dir():
            return d
    return here


def git_toplevel(path: str | os.PathLike) -> str | None:
    r = run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], check=False)
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


_COMMON: dict[str, Path] = {}


def git_common_root(path: str | os.PathLike) -> Path | None:
    """The main checkout of a repo, even when called from inside a linked worktree. A found root is
    remembered for the life of the process (one `ak status` asked git the same question nine times)."""
    key = os.path.abspath(path)
    if key in _COMMON:
        return _COMMON[key]
    r = run(["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"], check=False)
    if r.returncode != 0 or not r.stdout.strip():
        return None
    common = Path(r.stdout.strip())
    _COMMON[key] = common.parent if common.name == ".git" else common
    return _COMMON[key]


def kit_dir(root: str | os.PathLike) -> Path:
    return Path(root) / KIT_DIR


def config_path(root: str | os.PathLike) -> Path:
    return kit_dir(root) / CONFIG_NAME


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s or "project"


def project_id(root: str | os.PathLike, name: str | None = None) -> str:
    """Stable id for a project: '<slug of the main checkout's dir name>-<8 hex of its path>'.

    Worktrees of the same repo map to the same id, so every chat shares one state dir.
    Call it with name=None: renaming project.name must not orphan the board.
    """
    main = git_common_root(root) or Path(root).resolve()
    h = hashlib.sha256(str(main).encode()).hexdigest()[:8]
    return f"{slug(name or main.name)}-{h}"


def xdg_state_home() -> Path:
    v = os.environ.get("XDG_STATE_HOME")
    return Path(v) if v else Path.home() / ".local" / "state"


def unit_service(exec_start: str, env: dict[str, str] | None = None, workdir: Path | None = None) -> str:
    """The [Service] lines every unit ak writes shares. systemd starts a service with a bare PATH, so the
    unit carries the PATH of the shell that wrote it (claude, tmux and git are found); KillMode=process
    means a stop or restart ends only ak's own loop, not the tmux server and chats it started; and no
    Nice=, because the chats would inherit it. TMUX_TMPDIR and XDG_STATE_HOME go along when set, or the
    service would talk to another tmux server and keep its state in another folder."""
    def q(k: str, v: str) -> str:
        v = str(v).replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"')
        return f'Environment="{k}={v}"\n'
    keep = {k: os.environ[k] for k in ("TMUX_TMPDIR", "XDG_STATE_HOME") if os.environ.get(k)}
    env = {"PATH": os.environ.get("PATH") or os.defpath, **keep, **(env or {})}
    return ("[Service]\n" + (f"WorkingDirectory={workdir}\n" if workdir else "")
            + "".join(q(k, v) for k, v in env.items())
            + f"ExecStart={exec_start}\nRestart=on-failure\nRestartSec=15\nKillMode=process\n")


def xdg_config_home() -> Path:
    v = os.environ.get("XDG_CONFIG_HOME")
    return Path(v) if v else Path.home() / ".config"


def xdg_data_home() -> Path:
    v = os.environ.get("XDG_DATA_HOME")
    return Path(v) if v else Path.home() / ".local" / "share"


def plugins_dir() -> Path:
    """Installed plugin code, per user, outside every repo."""
    return xdg_data_home() / APP / "plugins"


def plugins_registry_path() -> Path:
    """What is installed, at which hash, with which grants, for which projects. JSON (the guard reads it)."""
    return xdg_config_home() / APP / "plugins.json"


def plugin_config_path(name: str) -> Path:
    """A plugin's private config: never inside a project's committed .agentrykit/config.toml."""
    return xdg_config_home() / APP / "plugins" / f"{name}.toml"


def plugin_state_dir(root: str | os.PathLike, name: str, create: bool = True) -> Path:
    """Per-project plugin state: <state>/plugins/<name>/."""
    d = state_dir(root, create=create) / "plugins" / name
    if create:
        d.mkdir(parents=True, exist_ok=True)
    return d


def plugin_state_dirs_everywhere(name: str) -> list[Path]:
    """Existing state dirs of a plugin across every project (what `ak plugin remove` leaves behind)."""
    override = os.environ.get("AGENTRYKIT_STATE_DIR")
    bases = [Path(override)] if override else sorted((xdg_state_home() / APP).glob("*"))
    return [d for b in bases if (d := b / "plugins" / name).is_dir()]


def env_owns(root: str | os.PathLike, env: dict | None = None) -> bool:
    """Whether the state-dir override in `env` (default os.environ) is meant for `root`: a kit chat sets
    AGENTRYKIT_STATE_DIR next to AGENTRYKIT_ROOT, its own project, so the override holds only for that project
    (any worktree of it). Without AGENTRYKIT_ROOT (tests, unusual setups) it holds for every root."""
    env = os.environ if env is None else env
    own = env.get("AGENTRYKIT_ROOT")
    if not own:
        return True
    a, b = Path(root).resolve(), Path(own).resolve()
    return a == b or project_id(a) == project_id(b)


def state_override(root: str | os.PathLike) -> Path | None:
    """AGENTRYKIT_STATE_DIR when it is meant for `root` (env_owns), else None."""
    v = os.environ.get("AGENTRYKIT_STATE_DIR")
    return Path(v) if v and env_owns(root) else None


def env_for(root: str | os.PathLike, base: dict | None = None) -> dict:
    """A child's environment run as the project at `root`: AGENTRYKIT_ROOT is `root`, and the caller's state
    dir goes along only when it belongs to `root` (a watcher started from another project's chat must not
    read that project's board)."""
    env = dict(os.environ if base is None else base)
    if env.get("AGENTRYKIT_STATE_DIR") and not env_owns(root, env):
        env.pop("AGENTRYKIT_STATE_DIR", None)
    env["AGENTRYKIT_ROOT"] = str(root)
    return env


def state_dir(root: str | os.PathLike, name: str | None = None, create: bool = True) -> Path:
    """Per-project state outside the repo: $XDG_STATE_HOME/agentrykit/<project-id>/.

    Override with AGENTRYKIT_STATE_DIR (tests, unusual setups, a kit chat); it holds only for the project
    AGENTRYKIT_ROOT names, when set (state_override).
    """
    override = state_override(root)
    d = override if override else xdg_state_home() / APP / project_id(root, name)
    if create:
        d.mkdir(parents=True, exist_ok=True)
    return d


# ---------- files ----------

def tighten_umask() -> None:
    """Board, packet and log files are never group- or world-writable, whatever the shell's umask (0002 is
    common): only this user's kit writes them. Called by the kit's own entry points, never on import."""
    os.umask(os.umask(0o022) | 0o022)


def atomic_write(path: str | os.PathLike, data: str | bytes, mode: int | None = None) -> Path:
    """Write via a temp file in the same dir + fsync + rename, so readers never see half a file."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = data.encode() if isinstance(data, str) else data
    if mode is None and p.exists():
        mode = p.stat().st_mode & 0o777
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=p.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    return p


class LockTimeout(TimeoutError):
    pass


@contextlib.contextmanager
def file_lock(path: str | os.PathLike, timeout: float | None = None, shared: bool = False):
    """flock(2) on `path` (created if missing). timeout=None waits forever, 0 = try once.

    The lock dies with the process, so a crashed holder never leaves a stale lock.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o644)
    kind = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    try:
        if timeout is None:
            fcntl.flock(fd, kind)
        else:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, kind | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise LockTimeout(f"lock busy: {p}") from None
                    time.sleep(0.05)
        yield p
    finally:
        os.close(fd)   # closing releases the lock


# ---------- processes ----------

def run(cmd: list[str] | str, cwd: str | os.PathLike | None = None, timeout: float | None = None,
        check: bool = False, env: dict | None = None, input: str | None = None) -> subprocess.CompletedProcess:
    """Run a command, capturing text output. A str runs through the shell; a list does not.

    A missing executable returns returncode 127 instead of raising; a timeout returns 124.
    """
    shell = isinstance(cmd, str)
    full_env = None
    if env:
        full_env = {**os.environ, **env}
    try:
        r = subprocess.run(cmd, cwd=cwd, shell=shell, capture_output=True, text=True,
                           timeout=timeout, env=full_env, input=input)
    except FileNotFoundError as e:
        r = subprocess.CompletedProcess(cmd, 127, "", str(e))
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = e.stderr.decode() if isinstance(e.stderr, bytes) else (e.stderr or "")
        r = subprocess.CompletedProcess(cmd, 124, out, err + f"\ntimed out after {timeout}s")
    if check and r.returncode != 0:
        raise subprocess.CalledProcessError(r.returncode, cmd, r.stdout, r.stderr)
    return r


def boot_id() -> str:
    """This boot of the machine ('' = can't tell). A claim made under another boot lost its chat in a
    reboot even when a pane with the same id exists now (tmux numbers panes from %0 again)."""
    if os.environ.get("AGENTRYKIT_BOOT_ID") is not None:     # tests, and a machine that wants its own
        return os.environ["AGENTRYKIT_BOOT_ID"].strip()
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        pass
    try:                                                     # macOS: the boot time stands in for an id
        r = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def which(name: str) -> str | None:
    return shutil.which(name)


def estimate_tokens(text: str) -> int:
    """Rough token count for English/Markdown/code: ~4 characters per token."""
    return (len(text) + 3) // 4
