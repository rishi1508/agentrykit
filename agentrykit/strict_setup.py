"""`ak strict setup`: the one-time, sudo-needing part of the strict tier on Linux / WSL2. A Mac needs an add-on (`_mac`).

It makes the users `ak-agent` and `ak-gate`, the group `ak-agents` (with the owner in it), the broker's
directory `/var/lib/agentrykit/<owner>`, the two root-owned entry scripts under `/opt/agentrykit/libexec`, the
sudoers drop-in (checked with `visudo -cf` before it is installed), and puts both users in `cron.deny` and
`at.deny`. It also shares the owner's Claude config dirs with the group through ACLs, so one `claude auth
login` by the owner serves every chat. The kit never opens the login file: it only looks at who may read it.

Every step first looks at the machine and is left out when it is already done, so running it again changes
nothing. `--dry-run` prints every command (and the files it would write) and runs none of them.

The machine is reached only through `Host` (read a file, stat a path, run a command), so the tests run the whole
plan against an in-memory system and never touch this one.
"""
from __future__ import annotations

import grp
import os
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

AGENT = "ak-agent"
GATE = "ak-gate"
GROUP = "ak-agents"
AGENT_HOME = "/var/lib/agentrykit-agent"
GATE_HOME = "/var/lib/agentrykit-gate"
STATE_BASE = "/var/lib/agentrykit"
LIBEXEC = "/opt/agentrykit/libexec"
AGENT_DIR = "/opt/agentrykit/agent"
AGENT_KIT = f"{AGENT_DIR}/bin/ak"
AGENT_LIB = f"{AGENT_DIR}/lib"                    # holds the package `agentrykit`, root-owned
KIT_STAMP = f"{AGENT_LIB}/.kit-hash"
AGENT_CLAUDE = f"{AGENT_DIR}/bin/claude"         # the agents cannot reach the owner's ~/.local/bin
CLAUDE_STAMP = f"{AGENT_DIR}/bin/.claude-sha256"
SYS_PYTHON = "/usr/bin/python3"
# In a shared Claude config dir these make Claude Code *run* something: they stay owner-only for writing
RUNS_CODE = ("settings.json", "settings.local.json", "CLAUDE.md", "hooks", "commands", "agents", "skills",
                  "plugins", ".mcp.json", "keybindings.json")
RUNS_CODE_DIRS = ("hooks", "commands", "agents", "skills", "plugins")
TOKEN_FILE = ".credentials.json"
NOLOGIN = "/usr/sbin/nologin"
VISUDO = "/usr/sbin/visudo"          # not on a plain user's PATH; it checks a file without root
SYSCTL_HARDLINKS = "/proc/sys/fs/protected_hardlinks"
SYSCTL_TIOCSTI = "/proc/sys/dev/tty/legacy_tiocsti"
# filesystems that ignore (or fake) Unix modes: a uid boundary on them is no boundary
NO_MODES = {"9p", "drvfs", "v9fs", "vfat", "msdos", "exfat", "ntfs", "ntfs3", "fuseblk", "cifs", "smb3", "smbfs"}
# a name that is safe in a sudoers line, a file name and a shell word (sudo skips drop-ins with '.' or '~')
NAME_OK = re.compile(r"^[a-z_][a-z0-9_.-]{0,31}$")


class SetupError(Exception):
    """A reason the setup will not start; nothing has been changed."""


@dataclass
class Step:
    what: str                               # one line for a person
    cmds: list[list[str]]                   # run in order; "{src}" is the temp file holding `content`
    content: str | None = None

    def lines(self) -> list[str]:
        out = [f"# {self.what}"]
        for c in self.cmds:
            out.append(" ".join(shlex.quote(w) if w != "{src}" else "<file below>" for w in c))
        if self.content is not None:
            out += ["  " + ln if ln else "" for ln in self.content.rstrip("\n").split("\n")]
        return out


class Host:
    """The real machine. Tests pass their own object with the same four methods (and `system` for a Mac)."""

    system = sys.platform

    def read(self, path: str) -> str | None:
        try:
            return Path(path).read_text()
        except OSError:
            return None

    def stat(self, path: str) -> tuple[str, str, int] | None:
        """(owner name, group name, permission bits) or None when missing."""
        try:
            st = os.stat(path)
        except OSError:
            return None
        return _name(pwd.getpwuid, st.st_uid), _name(grp.getgrgid, st.st_gid), stat.S_IMODE(st.st_mode)

    def run(self, cmd: list[str], capture: bool = False, input: str | None = None) -> subprocess.CompletedProcess:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            raise RuntimeError("strict setup must not touch the real machine from a test")   # belt and braces
        try:
            return subprocess.run(cmd, text=True, capture_output=capture, input=input,
                                  stdout=subprocess.DEVNULL if input is not None and not capture else None)
        except FileNotFoundError as e:
            return subprocess.CompletedProcess(cmd, 127, "", str(e))

    def mounts(self) -> str:
        return self.read("/proc/mounts") or ""


def _name(fn, ident: int) -> str:
    try:
        return fn(ident)[0]
    except KeyError:
        return str(ident)


# ---------- reading the machine ----------

def _db(host: Host, path: str) -> dict[str, list[str]]:
    """/etc/passwd or /etc/group as {name: fields}."""
    out = {}
    for ln in (host.read(path) or "").splitlines():
        if ln and not ln.startswith("#"):
            f = ln.split(":")
            out[f[0]] = f
    return out


def fs_type(host: Host, path: str) -> str:
    """The filesystem type of the longest mount point above `path` ('' when /proc/mounts says nothing)."""
    best, kind = "", ""
    p = os.path.abspath(path)
    for ln in host.mounts().splitlines():
        f = ln.split()
        if len(f) < 3:
            continue
        mnt = f[1].replace("\\040", " ")
        if (p == mnt or p.startswith(mnt.rstrip("/") + "/")) and len(mnt) >= len(best):
            best, kind = mnt, f[2]
    return kind


def no_modes(host: Host, path: str) -> str:
    """The fs type when `path` is on a filesystem that ignores Unix modes, else ''."""
    kind = fs_type(host, path)
    return kind if kind in NO_MODES else ""


def sudoers_name(owner: str) -> str:
    return f"/etc/sudoers.d/agentrykit-{owner.replace('.', '_')}"


def sudoers_text(owner: str) -> str:
    return (f"# AgentryKit strict tier for {owner} (written by `ak strict setup`; edit with visudo)\n"
            f"Defaults:{owner} use_pty\n"
            f"{owner} ALL=({AGENT},{GATE}) NOPASSWD: {LIBEXEC}/ak-agent-entry, {LIBEXEC}/ak-gate-entry\n")


def entry_text(user: str, home: str, kind: str) -> str:
    """The fixed entry sudo may run: a clean environment, the agent copy of the kit, nothing from the caller."""
    return f"""#!/bin/sh
# AgentryKit {kind} entry (installed by `ak strict setup`, root-owned): the only program sudo runs as {user}.
set -eu
[ "$(id -un)" = "{user}" ] || {{ echo "ak-{kind}-entry: must run as {user}" >&2; exit 1; }}
[ -x {AGENT_KIT} ] || {{ echo "ak-{kind}-entry: the agent copy of the kit is not installed (ak strict on)" >&2; exit 1; }}
cd {home}
exec /usr/bin/env -i HOME={home} USER={user} LOGNAME={user} LANG=C.UTF-8 TERM="${{TERM:-xterm-256color}}" \\
  AK_OWNER="${{SUDO_USER:-}}" DISABLE_AUTOUPDATER=1 \\
  PATH=/opt/agentrykit/agent/bin:/usr/local/bin:/usr/bin:/bin {AGENT_KIT} _entry {kind} "$@"
"""


def shim_text() -> str:
    """/opt/agentrykit/agent/bin/ak: the system python, isolated (-I: no env, no user site), on the copy."""
    return ("#!/bin/sh\n# AgentryKit agent copy (installed by `ak strict setup`, root-owned)\n"
            f"exec {SYS_PYTHON} -I -c 'import sys; sys.path.insert(0, \"{AGENT_LIB}\"); "
            "import agentrykit.__main__' \"$@\"\n")


def kit_dir() -> Path:
    return Path(__file__).resolve().parent


def kit_hash(pkg: Path | None = None) -> str:
    """sha256 over the package's files (names and bytes), caches left out."""
    import hashlib
    pkg = pkg or kit_dir()
    h = hashlib.sha256()
    for f in sorted(p for p in pkg.rglob("*") if p.is_file() and "__pycache__" not in p.parts
                    and p.suffix != ".pyc"):
        h.update(str(f.relative_to(pkg)).encode() + b"\0" + f.read_bytes() + b"\0")
    return h.hexdigest()


def file_sha(path: str) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _system(host) -> str:
    return "darwin" if getattr(host, "system", "linux") == "darwin" else "linux"


def _mac(host):
    """What knows how to do this on a Mac (logins.strict_mac: an add-on's); None on Linux."""
    if _system(host) != "darwin":
        return None
    from . import logins
    mac = logins.get().strict_mac()
    if mac is None:
        raise SetupError("the strict tier runs on Linux and WSL2 only, not on macOS (SAFETY.md)")
    return mac


def _acl_lines(host, path: str) -> list[str]:
    mac = _mac(host)
    if mac:
        return mac.acl_lines(host, path)
    r = host.run(["getfacl", "-p", "--omit-header", path], capture=True)
    return [ln.strip() for ln in (r.stdout or "").splitlines()] if r.returncode == 0 else []


def _agent_write(lines: list[str]) -> bool:
    """Does an ACL entry (or default entry) give ak-agent / ak-agents write?"""
    for ln in lines:
        entry = ln.split("#")[0].strip().removeprefix("default:")
        f = entry.split(":")
        if len(f) == 3 and f[0] in ("user", "group") and f[1] in (AGENT, GATE, GROUP) and "w" in f[2]:
            return True
    return False


def _protected_ok(host, path: str) -> bool:
    st = host.stat(path)
    return st is None or (not st[2] & 0o022 and not _agent_write(_acl_lines(host, path)))


def _kit_steps(host, sudo: list[str], claude_bin: str | None, root_group: str = "root") -> list[Step]:
    rg = root_group
    steps = []
    new = AGENT_LIB + ".new"
    want = kit_hash()
    if host.read(KIT_STAMP) != want:
        steps.append(Step(f"{AGENT_LIB}: the agent copy of the kit, root-owned (agents cannot change the code "
                          "the next agent or the gate runs)", [
            sudo + ["rm", "-rf", new],
            sudo + ["install", "-d", "-o", "root", "-g", rg, "-m", "0755", AGENT_DIR, f"{AGENT_DIR}/bin", new],
            sudo + ["cp", "-R", str(kit_dir()), f"{new}/agentrykit"],
            sudo + ["install", "-o", "root", "-g", rg, "-m", "0644", "{src}", f"{new}/.kit-hash"],
            sudo + ["chown", "-R", f"root:{rg}", new],
            sudo + ["chmod", "-R", "u=rwX,go=rX", new],
            sudo + ["rm", "-rf", AGENT_LIB],
            sudo + ["mv", new, AGENT_LIB]], want))
    text = shim_text()
    if host.read(AGENT_KIT) != text or host.stat(AGENT_KIT) != ("root", rg, 0o755):
        steps.append(Step(f"{AGENT_KIT}: runs the agent copy of the kit with {SYS_PYTHON}", [
            sudo + ["install", "-d", "-o", "root", "-g", rg, "-m", "0755", f"{AGENT_DIR}/bin"],
            sudo + ["install", "-o", "root", "-g", rg, "-m", "0755", "{src}", AGENT_KIT]], text))
    if claude_bin:
        sha = file_sha(claude_bin)
        if host.read(CLAUDE_STAMP) != sha:
            steps.append(Step(f"{AGENT_CLAUDE}: claude for the agents (a root-owned copy of {claude_bin})", [
                sudo + ["install", "-d", "-o", "root", "-g", rg, "-m", "0755", f"{AGENT_DIR}/bin"],
                sudo + ["install", "-o", "root", "-g", rg, "-m", "0755", claude_bin, AGENT_CLAUDE],
                sudo + ["install", "-o", "root", "-g", rg, "-m", "0644", "{src}", CLAUDE_STAMP]], sha))
    return steps


def _has_acl(host: Host, path: str) -> bool:
    r = host.run(["getfacl", "-p", "--omit-header", path], capture=True)
    lines = set((r.stdout or "").split()) if r.returncode == 0 else set()
    return f"group:{GROUP}:rwx" in lines and f"default:group:{GROUP}:rwx" in lines


def _has_x(host: Host, path: str) -> bool:
    r = host.run(["getfacl", "-p", "--omit-header", path], capture=True)
    return r.returncode == 0 and any(ln.startswith(f"group:{GROUP}:") and ln.endswith("x")
                                     for ln in (r.stdout or "").split())


# ---------- the plan ----------

def make_protected(n: str, p: str) -> list[str]:
    """The owner's command making a missing RUNS_CODE entry: a dir, an empty CLAUDE.md, or `{}` JSON."""
    if n in RUNS_CODE_DIRS:
        return ["mkdir", "-m", "0755", p]
    return ["install", "-m", "0644", "{src}" if n.endswith(".json") else "/dev/null", p]


def to_owner(owner: str, p: str, macos: bool = False) -> list[str]:
    """Run as root (`--owner`), setup's mkdir/install make root's entries; akd refuses those. This hands
    one back to the owner (macOS: the group stays the parent dir's, which is the owner's)."""
    return ["chown", owner if macos else f"{owner}:", p]


def protected_content(cmds: list[list[str]]) -> str | None:
    return "{}\n" if any("{src}" in c for c in cmds) else None


def plan(owner: str, claude_dirs: list[str], host: Host | None = None, *, home: str = "",
         as_root: bool = False, claude_bin: str | None = None, only_kit: bool = False) -> list[Step]:
    """The steps still to do, in order. Raises SetupError when the machine cannot take the strict tier.
    `claude_bin`: the owner's claude, copied for the agents; `only_kit`: just the agent copy (--update)."""
    host = host or Host()
    mac = _mac(host)
    if mac:
        return mac.plan(owner, claude_dirs, host, home=home, as_root=as_root, claude_bin=claude_bin, only_kit=only_kit)
    if not NAME_OK.match(owner):
        raise SetupError(f"owner name {owner!r} cannot go in a sudoers file as is; strict setup supports "
                         "plain login names (a-z, 0-9, _ . -)")
    if owner in ("root", AGENT, GATE):
        raise SetupError(f"run `ak strict setup` as the owner (the person), not as {owner}")
    for p in [STATE_BASE.rsplit("/", 1)[0], *claude_dirs]:
        kind = no_modes(host, p)
        if kind:
            raise SetupError(f"{p} is on {kind}, which ignores Unix permissions: the strict tier needs a Linux "
                             "filesystem (in WSL2 keep repos, state and ~/.claude under /home, not /mnt/c)")
    sudo = [] if as_root else ["sudo"]
    if only_kit:
        return _kit_steps(host, sudo, claude_bin)
    steps: list[Step] = []
    users, groups = _db(host, "/etc/passwd"), _db(host, "/etc/group")

    if GROUP not in groups:
        steps.append(Step(f"group {GROUP}", [sudo + ["groupadd", "--system", GROUP]]))
    for user, uhome, kind in ((AGENT, AGENT_HOME, "agent"), (GATE, GATE_HOME, "gate")):
        if user not in users:
            steps.append(Step(f"user {user} ({kind}s; no password, no login shell)", [sudo + [
                "useradd", "--system", "--gid", GROUP, "--home-dir", uhome, "--create-home",
                "--shell", NOLOGIN, user]]))
        else:
            f = users[user]
            if len(f) > 6 and f[6] != NOLOGIN:
                steps.append(Step(f"{user} gets no login shell", [sudo + ["usermod", "--shell", NOLOGIN, user]]))
            gid = groups.get(GROUP, [None, None, None])[2]
            if gid is not None and len(f) > 3 and f[3] != gid:
                steps.append(Step(f"{user}'s group is {GROUP}", [sudo + ["usermod", "--gid", GROUP, user]]))
    members = groups.get(GROUP, ["", "", "", ""])
    if owner not in (members[3].split(",") if len(members) > 3 else []):
        steps.append(Step(f"{owner} joins {GROUP} (to read and clean agent files; takes effect when you sign in again)",
                          [sudo + ["usermod", "--append", "--groups", GROUP, owner]]))

    sdir = f"{STATE_BASE}/{owner}"
    for path in (sdir, f"{sdir}/xfer"):
        if host.stat(path) != (owner, GROUP, 0o750):
            steps.append(Step(f"{path}, {owner}:{GROUP} 0750 (akd's socket and bundles)",
                              [sudo + ["install", "-d", "-o", owner, "-g", GROUP, "-m", "0750", path]]))

    for user, uhome, kind in ((AGENT, AGENT_HOME, "agent"), (GATE, GATE_HOME, "gate")):
        path, text = f"{LIBEXEC}/ak-{kind}-entry", entry_text(user, uhome, kind)
        if host.read(path) != text or host.stat(path) != ("root", "root", 0o755):
            steps.append(Step(f"{path}, root-owned 0755 (what sudo may run as {user})", [
                sudo + ["install", "-d", "-o", "root", "-g", "root", "-m", "0755", LIBEXEC],
                sudo + ["install", "-o", "root", "-g", "root", "-m", "0755", "{src}", path]], text))

    path, text = sudoers_name(owner), sudoers_text(owner)
    if host.read(path) != text or host.stat(path) != ("root", "root", 0o440):
        steps.append(Step(f"{path}, checked by visudo before it is installed", [
            [VISUDO, "-cf", "{src}"],
            sudo + ["install", "-o", "root", "-g", "root", "-m", "0440", "{src}", path]], text))

    for deny in ("/etc/cron.deny", "/etc/at.deny"):
        have = (host.read(deny) or "").split()
        missing = [u for u in (AGENT, GATE) if u not in have]
        if missing:
            steps.append(Step(f"{', '.join(missing)} in {deny}", [sudo + ["tee", "-a", deny]],
                              "".join(u + "\n" for u in missing)))

    # The owner's Claude config dirs are shared with the group, so the owner's one
    # `claude auth login` refreshes every chat. Default ACLs give new files the group too. No sudo: the owner
    # owns these. The path above each dir needs only search (x) for the group.
    for d in claude_dirs:
        for up in _ancestors(d, home):
            if not _has_x(host, up):
                steps.append(Step(f"{GROUP} may pass through {up} (search only, no listing)",
                                  [["setfacl", "-m", f"g:{GROUP}:--x", up]]))
        if host.stat(d) is None:
            steps.append(Step(f"{d} (Claude config dir) created", [["mkdir", "-p", "-m", "0700", d]]
                              + ([to_owner(owner, d)] if as_root else [])))
        sharing = host.stat(d) is None or not _has_acl(host, d)
        if sharing:
            steps.append(Step(f"{d} shared with {GROUP} (read and write; new files too)", [
                ["setfacl", "-R", "-m", f"g:{GROUP}:rwX", d],
                ["setfacl", "-R", "-d", "-m", f"g:{GROUP}:rwX", d]]))
        # what makes Claude Code run something stays owner-only for writing. Every one of them is made
        # now (by the owner), dirs and files alike, so an agent cannot create one later; a new one under the
        # shared dir's default ACL would be group-writable, hence -b after making it.
        cmds, names = [], []
        for n in RUNS_CODE:
            p = f"{d}/{n}"
            made = host.stat(p) is None
            if made:
                cmds.append(make_protected(n, p))
                if as_root:
                    cmds.append(to_owner(owner, p))
            if made or sharing or not _protected_ok(host, p):
                cmds += [["setfacl", "-R", "-b", p], ["chmod", "-R", "go-w", p]]
                names.append(n)
        if cmds:
            steps.append(Step(f"{d}: {', '.join(names)} writable by {owner} only (agents may not change what "
                              "Claude runs)", cmds, protected_content(cmds)))
    steps += _kit_steps(host, sudo, claude_bin)
    return steps


# ---------- checking a shared Claude config dir (akd at start and hourly, ak doctor) ----------

FIX = "ak strict setup --fix"


def owner_claude_procs(owner_uid: int) -> list[tuple[int, str]]:
    """(pid, Claude config dir) of the owner's own running claude processes, from /proc."""
    out = []
    for p in Path("/proc").iterdir() if Path("/proc/self").is_dir() else ():
        if not p.name.isdigit():
            continue
        try:
            if p.stat().st_uid != owner_uid:
                continue
            argv0 = (p / "cmdline").read_bytes().split(b"\0")[0].decode(errors="replace")
            if os.path.basename(argv0) != "claude":
                continue
            env = dict(kv.split("=", 1) for kv in (p / "environ").read_bytes().decode(errors="replace")
                       .split("\0") if "=" in kv)
        except OSError:
            continue
        out.append((int(p.name), env.get("CLAUDE_CONFIG_DIR") or os.path.join(env.get("HOME", "~"), ".claude")))
    return out


def shared_dir_problems(d: str, owner_uid: int, host, *, procs=None) -> list[tuple[str, str, str]]:
    """(path, problem, fix) for a Claude config dir shared with the agents; [] when it is right."""
    out: list[tuple[str, str, str]] = []
    try:
        st = os.lstat(d)
    except OSError:
        return [(d, "missing", "ak strict setup")]
    if st.st_uid != owner_uid:
        out.append((d, f"owned by uid {st.st_uid}, not the owner", f"sudo chown {owner_uid} {d}"))
    if f"default:group:{GROUP}:rwx" not in _acl_lines(host, d):
        out.append((d, f"no default ACL for {GROUP} (files Claude makes would not be shared)", FIX))
    for n in RUNS_CODE:
        top = os.path.join(d, n)
        if not os.path.lexists(top):
            continue
        walk = [top] + ([os.path.join(r, x) for r, ds, fs in os.walk(top) for x in ds + fs]
                        if os.path.isdir(top) and not os.path.islink(top) else [])
        for p in walk:
            s = os.lstat(p)
            why = (f"owned by uid {s.st_uid}, not the owner" if s.st_uid != owner_uid else
                   "group or others can write it" if s.st_mode & 0o022 else
                   "an ACL lets the agents write it" if _agent_write(_acl_lines(host, p)) else "")
            if why:
                out.append((p, why, FIX))
                break
    real = os.path.realpath(d)
    for r, ds, fs in os.walk(d):
        for x in ds + fs:
            p = os.path.join(r, x)
            if os.path.islink(p):
                t = os.path.realpath(p)
                if t != real and not t.startswith(real + os.sep):
                    out.append((p, f"symlink points outside the shared dir ({t})", f"rm {p}"))
    tok = os.path.join(d, TOKEN_FILE)
    mac = _mac(host)
    if mac and not os.path.isfile(tok):
        out.append(mac.no_login_file(tok))
    if os.path.isfile(tok):
        mode = os.stat(tok).st_mode
        readable = False
        for ln in _acl_lines(host, tok):
            entry, _, eff = ln.partition("#effective:")
            f = entry.strip().split(":")
            if len(f) == 3 and f[0] == "group" and f[1] == GROUP:
                readable = "r" in (eff.strip() or f[2])
        if not readable:
            out.append((tok, f"the login is not readable by {AGENT}", FIX))
        if mode & 0o004:
            out.append((tok, "the login is world-readable", f"chmod o-rwx {tok}"))
    if procs is None and mac:
        procs = lambda: mac.claude_procs(host, owner_uid)   # noqa: E731
    for pid, cdir in (procs or (lambda: owner_claude_procs(owner_uid)))():
        if os.path.realpath(os.path.expanduser(cdir)) == real:
            out.append((d, f"your own claude (pid {pid}) runs on this shared dir: an agent's MCP or trust entry "
                        "would run as you", "use an unshared CLAUDE_CONFIG_DIR for your own sessions"))
    return out


def _ancestors(d: str, home: str) -> list[str]:
    """The dirs between the owner's home (included) and `d` (excluded); none when `d` is outside home."""
    if not home:
        return []
    h, p = Path(home), Path(d)
    if p == h or not p.is_relative_to(h):
        return []
    out, cur = [], p.parent
    while True:
        out.append(str(cur))
        if cur == h:
            break
        cur = cur.parent
    return list(reversed(out))


def apply(steps: list[Step], host: Host | None = None, out=print) -> int:
    """Run each step; stop at the first failing command (the rest is reported, not run)."""
    host = host or Host()
    for i, s in enumerate(steps, 1):
        out(f"[{i}/{len(steps)}] {s.what}")
        src = None
        try:
            if s.content is not None:
                fd, src = tempfile.mkstemp(prefix="ak-strict-")
                with os.fdopen(fd, "w") as f:
                    f.write(s.content)
                os.chmod(src, 0o644)
            for c in s.cmds:
                if "tee" in c[:2]:      # appends `content` to the file named last
                    r = host.run(c, input=s.content or "")
                else:
                    r = host.run([src if w == "{src}" else w for w in c])
                if r.returncode != 0:
                    out(f"failed: {' '.join(c)} (exit {r.returncode}); stopped, {len(steps) - i} step(s) not run")
                    return 1
        finally:
            if src:
                os.unlink(src)
    return 0


def kernel_notes(host: Host | None = None) -> list[tuple[str, str, str, str]]:
    """(status, name, detail, fix) for the kernel switches the boundary leans on (doctor shows them)."""
    host = host or Host()
    out = []
    hl = (host.read(SYSCTL_HARDLINKS) or "").strip()
    if hl == "1":
        out.append(("ok", "protected links", "fs.protected_hardlinks = 1", ""))
    elif hl:
        out.append(("fail", "protected links", f"fs.protected_hardlinks = {hl}: an agent can hard-link your "
                    "files into its own dirs", "echo fs.protected_hardlinks=1 | sudo tee /etc/sysctl.d/60-"
                    "agentrykit.conf && sudo sysctl --system"))
    ti = (host.read(SYSCTL_TIOCSTI) or "").strip()
    if ti == "0":
        out.append(("ok", "tty injection", "dev.tty.legacy_tiocsti = 0", ""))
    elif ti:
        out.append(("warn", "tty injection", "dev.tty.legacy_tiocsti = 1 (sudo's use_pty still keeps agents off "
                    "your terminal)", "echo dev.tty.legacy_tiocsti=0 | sudo tee -a /etc/sysctl.d/60-agentrykit"
                    ".conf && sudo sysctl --system"))
    else:
        out.append(("ok", "tty injection", "kernel has no legacy_tiocsti switch; sudo's use_pty covers it", ""))
    return out


def installed(host: Host | None = None) -> bool:
    """Has `ak strict setup` run on this machine (the agent user exists)?"""
    host = host or Host()
    if _system(host) == "darwin":
        from . import logins
        mac = logins.get().strict_mac()
        return bool(mac and mac.installed(host))
    return AGENT in _db(host, "/etc/passwd")


# ---------- the command ----------

def default_claude_dirs() -> list[str]:
    """The Claude config dirs of this project's agents, else $CLAUDE_CONFIG_DIR, else ~/.claude."""
    dirs: list[str] = []
    try:
        from . import account as A
        from . import config as C
        from . import util
        root = util.find_project_root()
        if root and util.config_path(root).is_file():
            dirs = A.configured(C.load(root).tree())
    except Exception:  # noqa: BLE001  a broken project config must not stop the machine setup
        dirs = []
    if not dirs:
        dirs = [os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"]
    return [os.path.abspath(os.path.expanduser(d)) for d in dirs]


def cmd_setup(a) -> int:
    if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        print("ak strict setup: Linux and WSL2 only", file=sys.stderr)
        return 2
    as_root = os.geteuid() == 0
    owner = a.owner or (None if as_root else pwd.getpwuid(os.getuid())[0])
    if not owner:
        print("ak strict setup: run it as yourself (it asks sudo for each step), or pass --owner", file=sys.stderr)
        return 2
    dirs = [os.path.abspath(os.path.expanduser(d)) for d in a.claude_dir] if a.claude_dir else default_claude_dirs()
    try:
        home = pwd.getpwnam(owner).pw_dir
    except KeyError:
        home = ""
    found = shutil.which("claude")
    claude_bin = os.path.realpath(found) if found else None
    try:
        steps = plan(owner, dirs, home=home, as_root=as_root, claude_bin=claude_bin,
                     only_kit=bool(getattr(a, "update", False)))
    except SetupError as e:
        print(f"ak strict setup: {e}", file=sys.stderr)
        return 2
    if not steps:
        print(f"strict setup: already done for {owner} (users {AGENT}, {GATE}; group {GROUP}; sudoers; "
              f"{STATE_BASE}/{owner}; Claude dirs {', '.join(dirs)})")
        return 0
    print(f"strict setup for {owner}: {len(steps)} step(s)\n")
    for s in steps:
        print("\n".join(s.lines()))
    print()
    if a.dry_run:
        print("dry run: nothing changed")
        return 0
    if not a.yes:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            print("nothing changed: run it in a terminal to confirm, or add --yes")
            return 1
        if input("run these? [y/N] ").strip().lower() not in ("y", "yes"):
            print("nothing changed")
            return 1
    rc = apply(steps)
    if rc == 0:
        print(f"\ndone. Log out and in once so {owner} is in {GROUP}; then `ak doctor`.")
    return rc


def register(sub) -> None:
    p = sub.add_parser("strict", help="the strict tier: agents run as their own Unix user (needs sudo once)")
    ss = p.add_subparsers(dest="strict_cmd", metavar="<step>")
    s = ss.add_parser("setup", help="make the ak-agent/ak-gate users, group, sudoers file and dirs "
                                          "(Linux/WSL2)")
    s.add_argument("--dry-run", action="store_true", help="print every command and file, change nothing")
    s.add_argument("--yes", "-y", action="store_true", help="run without asking")
    s.add_argument("--owner", help="the owner's login (default: you)")
    s.add_argument("--fix", action="store_true",
                   help="put the shared Claude config dirs' ACLs and owner-only files back (the same steps as a rerun)")
    s.add_argument("--update", action="store_true",
                   help="only refresh the agents' root-owned copy of the kit and of claude under /opt/agentrykit")
    s.add_argument("--claude-dir", action="append", default=[],
                   help="a Claude config dir to share with the agents (repeatable; default: the project's, "
                        "else $CLAUDE_CONFIG_DIR, else ~/.claude)")
    s.set_defaults(func=cmd_setup)
    from . import strict_migrate
    strict_migrate.register(ss)
    p.set_defaults(func=lambda a: (p.print_help(), 0)[1])
