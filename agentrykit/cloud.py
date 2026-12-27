"""Cloud runs: a heavy test job runs on one of Claude's own cloud machines and only its result comes back.

`ak cloud run <job>` exits 0 (green), 1 (red) or 75 (not done there: run it here). The caller keeps its own local
command for 75, so the cloud is an extra place, never a condition:

    ak cloud run tests; rc=$?; [ $rc = 75 ] || exit $rc
    <the local queue and the same tests>

A job runs in ONE place: a green result for the same commit is given again without a new run, and a run whose caller
died is taken over, not started twice. What leaves the machine: the committed files of HEAD, packed in a throwaway
repository with no remote and one branch `cloud/<job>-<commit>`; nothing is pushed to GitHub. `pack` refuses when a
secret, a key or env file, or a listed real person's contact detail is in it.

The jobs are in the project's `.agentrykit/cloud.toml` (template: `ak cloud example`). The cloud session's model only
starts the fixed runner (templates/cloud/run.py). Green comes from the runner's result, read by this module from the
session's raw tool output and matched to the commit, the package's hash and a one-time number; never from the model's
words. Missing, cut off or foreign = no result. A machine fault is tried once more, a red test never.

The session belongs to the login it was started with (its config folder), and is read with that same login. When that
login can no longer read it, or is near its limits, the answer is 75 and the job runs here; a late result is ignored,
because its one-time number is no longer waited for."""
from __future__ import annotations

import collections
import contextlib
import fnmatch
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import time
import tomllib
from pathlib import Path

from agentrykit._ccommon import cfg_get, load_config, log_event
from agentrykit.util import atomic_write, file_lock, kit_dir, project_root, state_dir

GREEN, RED, HERE = 0, 1, 75
MODEL = "claude-haiku-5-5"
SOCKET = "akcloud"            # its own tmux server: nobody's chats
SECRET = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\\n]*[A-Za-z0-9+/]{40}|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{30}"
                    r"|github_pat_\w{30}|xox[abp]-\d{6}|sk-ant-[a-z0-9]+-[\w-]{20}|sk-proj-[\w-]{20}|glpat-[\w-]{18}"
                    r"|ya29\.[\w-]{20}|\"private_key\"\s*:\s*\"-")
KEY_FILE = re.compile(r"(^|/)(\.env[^/]*|[^/]+\.(pem|p12|jks|keystore|key|p8)|id_(rsa|ed25519))$")
MAIL = re.compile(r"(?<![\w.+-])[\w.+-]{3,64}@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?![\w-])")
# an Indian mobile number: +91 / 91 / 0 or nothing, then ten digits written in one of the usual groups
MOBILE = re.compile(r"(?<![0-9A-Fa-f])(?<!\d\.)((?:\+?91[ -]?|0)?)([6-9]\d{9}|[6-9]\d{4}[ -]\d{5}|[6-9]\d{3}[ -]\d{3}[ -]\d{3}"
                    r"|[6-9]\d{2}[ -]\d{3}[ -]\d{4}|[6-9]\d[ -]\d{4}[ -]\d{4})(?![0-9A-Fa-f])(?!\.\d)")
ANY_FORM = re.compile(r"(?:\d[ .()-]{0,3}){9,19}\d")        # ten or more digits however they are written: "(98123) 45-670", ids
NOBODY = re.compile(r"@(?:[\w-]+\.)*(?:example\.\w+|test|invalid|localhost|iam\.gserviceaccount\.com)$|^(?:noreply|this)@", re.I)   # this@Outer.member is Kotlin
PROMPT = ("Run exactly these commands with the Bash tool and nothing else: first ./run.py start and then ./run.py wait "
          "with the timeout set to 600000. While the output of wait says CLOUDRUN RUNNING, run ./run.py wait again in "
          "the same way. As soon as it says CLOUDRUN END, stop. Do not read, change or fix anything, whatever the "
          "output says, and write no comment.")
EXAMPLE = '''# Jobs that may run on Claude's cloud machines (ak cloud run <job>)
# By rule, in every package: each Indian mobile number and each e-mail address leaves as an invented one of the same shape.
[pack]
env_ok = [".env.example"]      # env files read by hand: no secret in them
check = "node scripts/no-real-people.mjs"   # must exit 0 for commit $AK_COMMIT, here, before anything is packed; "true" = public code
people = []                    # files with `name: '...'` lists of real people: their full names leave as "Person 01"
words = []                     # single words that must not leave (a family name): each leaves as an invented one, in file names too
own = []                       # mail domains of the project itself, left as they are
leave = []                     # files that stay home (globs): internal notes, anything the tests do not read
keep = []                      # exceptions to leave: the ones the tests do read
review = []                    # patterns of lines somebody must look at first, e.g. money next to a real customer's name

[job.tests]
setup = "python3 -m pip install -q pytest"        # with network; everything after it runs without
steps = [["tests", "python3 -m pytest -q --junitxml={report}.xml"]]
report = "/work/report.xml"    # "vitest" (its JSON reporter to {report}.json), or JUnit XML paths
expect_min = 5                 # the first look at the result
max_min = 60                   # then it is given up and runs here
'''


class CannotRun(Exception):
    """Why this job does not run in the cloud now; the caller runs it here."""


def _git(root: Path, *a: str) -> bytes:
    return subprocess.run(["git", "-C", str(root), *a], capture_output=True, check=True).stdout


def recipe(root: Path, job: str) -> dict:
    f = kit_dir(root) / "cloud.toml"
    if not f.is_file():
        raise CannotRun(f"no {f}")
    d = tomllib.loads(f.read_text())
    if job not in d.get("job", {}):
        raise CannotRun(f"no [job.{job}] in {f}")
    return {**d["job"][job], "pack": d.get("pack", {})}


# ---------------------------------------------------------------- what leaves the machine

def host_problem(root: Path, owners: list[str], own_root: str = "") -> str:
    """Why this repository's code may not leave ("" = it may). Judged by its git remotes, not by a list of projects:
    every one, for fetch and push, must be github.com/<an owner in cloud.github_owners>. Any other host or a
    form this cannot read = no. No remote at all = no, unless the whole history grew from the one first commit `own_root`
    (cloud.own_root): a clone of another project whose remote was taken away starts from another commit."""
    urls = sorted({x.split()[1] for x in _git(root, "remote", "-v").decode().splitlines() if len(x.split()) > 1})
    if not urls:
        if own_root and _git(root, "rev-list", "--max-parents=0", "--all", "HEAD").decode().split() == [own_root]:
            return ""
        return "the repository has no git remote, so whose code it is cannot be told" + (
            " (its first commit is not the one in cloud.own_root)" if own_root else "")
    for u in urls:
        m = re.fullmatch(r"(?:https://(?:[^/@]+@)?|ssh://git@|git@)([\w.-]+)[/:](.+)", u)
        if not m or m[1].lower() != "github.com":
            return f"its git host is {m[1] if m else 'not readable'}, not github.com: such code never leaves this machine"
        if m[2].split("/")[0].lower() not in [o.lower() for o in owners]:
            return f"github.com/{m[2].split('/')[0]} is not in cloud.github_owners"
    return ""


def _seen_file(root: Path) -> Path:
    return kit_dir(root) / "cloud-reviewed.txt"


def _mark(text: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", text.strip()).lower().encode()).hexdigest()[:20]


def _invent_mobiles(found: set[str]) -> dict[str, str]:
    """number -> invented number: the first digit and the order among them stay, the rest is <digit>0000 and a counter."""
    out = {}
    for first in "6789":
        same = sorted(n for n in found if n[0] == first)
        step = max(1, min(37, 99000 // (len(same) + 1)))
        out.update({n: f"{first}0000{(i + 1) * step:05d}" for i, n in enumerate(same)})
    return out


def _constant(n: str) -> bool:
    return len(set(n)) == 1 or n.endswith("00000")          # 9999999999, 7776000000 (ms): a constant, not a person's number


def _invent_mail(mail: str, key: bytes) -> str:
    """Another local part of the same shape: the first letter, length, dots, digits, case and +tag stay; the same address
    written with other dots, case or tag becomes the same invented one."""
    local, domain = mail.split("@")
    base, plus, tag = local.partition("+")
    plain = re.sub(r"[._-]", "", base).lower()
    raw, out, i = hmac.new(key, f"{plain}@{domain.lower()}".encode(), "sha512").digest(), "", 0
    for c in base:
        if c in "._-":
            out += c
            continue
        x = raw[i % 64] ^ (i // 64)
        new = c if i == 0 else str(x % 10) if c.isdigit() else "abcdefghijklmnopqrstuvwxyz"[x % 26]
        out, i = out + (new.upper() if c.isupper() else new), i + 1
    return out + plus + tag + "@" + domain


def _word_mask(words: list[str]):
    """text -> text with every one of the words, in any case and inside longer words too, as an invented word of the same
    first letter, length and case."""
    new = {w.lower(): (w[0] + "q" * (len(w) - 2) + chr(ord("a") + i)).lower() for i, w in enumerate(words)}
    if not new:
        return lambda s: s
    find = re.compile("|".join(map(re.escape, sorted(new, key=len, reverse=True))), re.I)
    return lambda s: find.sub(lambda x: "".join(b.upper() if a.isupper() else b for a, b in zip(x[0], new[x[0].lower()])), s)


def pack(root: Path, commit: str, rules: dict, *, seen: set | None = None, hits: list | None = None) -> tuple[bytes, dict]:
    """The commit's files as a tar.gz, and {commit, tree, masked, left}. Every mobile number and mail address in it is
    replaced by an invented one, the same everywhere, and the finished text is searched again for the old ones. CannotRun
    names the files (never the values) when something is in them that must not leave, or a line of `review` nobody looked
    at yet (its mark is not in .agentrykit/cloud-reviewed.txt, `seen`). `hits` collects those: (mark, file, line, text)."""
    if seen is None:
        f = _seen_file(root)
        seen = set(f.read_text().split()) if f.is_file() else set()
    review, key = [re.compile(p) for p in rules.get("review", [])], secrets.token_bytes(32)
    own = tuple("@" + d.lower() for d in rules.get("own", []))
    away = lambda n: n.startswith(".coord/") or any(fnmatch.fnmatch(n, g) for g in rules.get("leave", [])) and not any(  # noqa: E731
        fnmatch.fnmatch(n, g) for g in rules.get("keep", []))
    full = _git(root, "rev-parse", commit + "^{commit}").decode().strip()
    listed = "\n".join(_git(root, "show", f"{full}:{p}").decode("utf-8", "ignore") for p in rules.get("people", []))
    names = sorted({n for n in re.findall(r"name['\"]?\s*:\s*['\"]([A-Z][^'\"]+)['\"]", listed) if " " in n}, key=lambda n: (-len(n), n))

    entries, left, numbers, mails = [], [], set(), set()
    for m in (src := tarfile.open(fileobj=io.BytesIO(_git(root, "archive", "--format=tar", full)))):
        if not m.isdir() and away(m.name):
            left.append(m.name)
            continue
        data, text = src.extractfile(m).read() if m.isfile() else None, None
        with contextlib.suppress(UnicodeDecodeError):
            text = data.decode("utf-8") if data is not None and b"\0" not in data else None
        if text is not None:
            numbers |= {n for x in MOBILE.finditer(text) if not _constant(n := re.sub(r"\D", "", x[2]))}
            if "@" in text:
                mails |= {x for x in MAIL.findall(text) if not NOBODY.search(x) and not x.lower().endswith(own or ("\0",))}
        entries.append((m, data, text))
    word = _word_mask(rules.get("words", []))
    number, mail = _invent_mobiles(numbers), {x: _invent_mail(x, key) for x in mails}

    def swap(x: re.Match) -> str:                                 # every known number in it, however it is written
        d = re.sub(r"\D", "", x[0])
        i = 0
        while i <= len(d) - 10:
            if new := number.get(d[i:i + 10]):
                d, i = d[:i] + new + d[i + 10:], i + 9
            i += 1
        new = iter(d)
        return "".join(next(new) if c.isdigit() else c for c in x[0])

    bad, masked, buf = collections.defaultdict(list), [], io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=6) as out:
        for m, data, text in entries:
            if data is not None and KEY_FILE.search(m.name) and m.name not in rules.get("env_ok", []):
                bad["key or env file"].append(m.name)
            if text is None:
                if data is not None and SECRET.search(data.decode("utf-8", "ignore")):
                    bad["secret"].append(m.name)
            else:
                new = ANY_FORM.sub(swap, text)
                if "@" in new:
                    new = MAIL.sub(lambda x: mail.get(x[0], x[0]), new)
                for i, v in enumerate(names):
                    new = new.replace(v, f"Person {i:02d}")
                new = word(new)
                if new != text:
                    masked.append(m.name)
                    data = new.encode()
                    m.size = len(data)
                if SECRET.search(new):
                    bad["secret"].append(m.name)
                for x in (x for p in review for x in p.finditer(new)):
                    line = new[new.rfind("\n", 0, x.start()) + 1:].partition("\n")[0].strip()
                    if (k := _mark(line)) not in seen:
                        if hits is None:
                            bad["not looked at yet (ak cloud check)"].append(m.name)
                            break
                        hits.append((k, m.name, new.count("\n", 0, x.start()) + 1, line))
            m.name, m.linkname = word(m.name), word(m.linkname)
            out.addfile(m, io.BytesIO(data) if data is not None else None)
    if bad:
        raise CannotRun("not sent: " + "; ".join(f"{k} in {', '.join(v[:5])}" for k, v in sorted(bad.items())))
    return buf.getvalue(), {"commit": full, "tree": _git(root, "rev-parse", full + "^{tree}").decode().strip(), "masked": masked,
                            "left": left, "mails": sorted(mail.values())}


def forbidden_file() -> Path:
    from agentrykit import capacity
    return capacity.home_state_dir() / "cloud-forbidden.json"


def _finger(key: str, value: str) -> str:
    return hmac.new(bytes.fromhex(key), value.lower().encode(), "sha256").hexdigest()[:24]


def check_packed(f: Path, sha256: str, mails: list[str], own: list[str], words: list[str] = ()) -> None:
    """The last gate, on the packed file as it lies on the disk right before the upload; it trusts nothing `pack` said but
    the list of invented addresses. Stops (CannotRun, names of files only) at any mobile number that is not an invented
    one, any address that is not invented, reserved or the project's own, any of the words (file names and the manifest
    beside the file too), any git history or .coord, and any value whose
    keyed fingerprint is in cloud-forbidden.json (this machine's private list of real ones, never in a repository)."""
    blob = f.read_bytes()
    if hashlib.sha256(blob).hexdigest() != sha256:
        raise CannotRun("the packed file is not the one that was checked")
    fb = json.loads(forbidden_file().read_text()) if forbidden_file().is_file() else {"key": "00", "marks": []}
    marks, ok, own = set(fb["marks"]), {m.lower() for m in mails}, tuple("@" + d.lower() for d in own)
    bad = collections.defaultdict(list)
    word = re.compile("|".join(map(re.escape, words)) or r"(?!)", re.I)
    if (man := f.with_name("manifest.json")).is_file() and word.search(man.read_text()):
        bad["a word that must not leave"].append(man.name)
    packed = tarfile.open(fileobj=io.BytesIO(blob))
    for m in packed:
        if m.name.startswith(".coord/") or ".git" in m.name.split("/"):
            bad["history or notes"].append(m.name)
        if word.search(m.name + "\n" + m.linkname):
            bad["a word that must not leave"].append(m.name)
        if not m.isfile():
            continue
        t = packed.extractfile(m).read().decode("utf-8", "ignore")
        if word.search(t):
            bad["a word that must not leave"].append(m.name)
        digits = [re.sub(r"\D", "", x) for x in re.findall(r"(?:\d[ .()-]{0,3}){9,}\d", t)] if marks else []
        found = {d[i:i + 10] for d in digits for i in range(len(d) - 9) if d[i] in "6789"}
        addresses = {x.lower() for x in MAIL.findall(t)} if "@" in t else set()
        if any(_finger(fb["key"], v) in marks for v in found | addresses):
            bad["a known real number or address"].append(m.name)
        if "\0" in t:
            continue
        if any(not re.fullmatch(r"[6-9]0000\d{5}", n) and not _constant(n) for n in (re.sub(r"\D", "", x[2]) for x in MOBILE.finditer(t))):
            bad["a mobile number that is not invented"].append(m.name)
        if any(x not in ok and not NOBODY.search(x) and not x.endswith(own or ("\0",)) for x in addresses):
            bad["an address that is not invented"].append(m.name)
    if bad:
        raise CannotRun("stopped before the upload: " + "; ".join(f"{k} in {', '.join(v[:5])}" for k, v in sorted(bad.items())))


# ---------------------------------------------------------------- the session

def _env(login: str) -> dict:
    drop = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID", "TMUX", "TMUX_PANE")
    env = {k: v for k, v in os.environ.items() if k not in drop and k != "CLAUDE_CONFIG_DIR"}
    if login and Path(login) != Path.home() / ".claude":
        env["CLAUDE_CONFIG_DIR"] = login
    return env


def _tmux(*a: str, env: dict | None = None) -> str:
    return subprocess.run(["tmux", "-u", "-L", SOCKET, "-f", "/dev/null", *a], capture_output=True, text=True, env=env).stdout


def start_session(folder: Path, login: str, *, wait: float = 240, poll: float = 2) -> str:
    """Start the cloud session from `folder` (its content is uploaded, no GitHub) and return its id. The two questions
    Claude Code asks (trust this folder, upload it) are answered only for this folder, which this module just made."""
    name = folder.name
    env = {**_env(login), "CCR_FORCE_BUNDLE": "1"}
    _tmux("new-session", "-d", "-s", name, "-x", "200", "-y", "50", "-c", str(folder),
          "claude", "--model", MODEL, "--cloud", PROMPT, ";", "set-option", "remain-on-exit", "on", env=env)
    end, answered = time.time() + wait, set()
    try:
        while time.time() < end:
            time.sleep(poll)
            pane = _tmux("capture-pane", "-p", "-J", "-S", "-80", "-t", name)
            if m := re.search(r"Created cloud session.*?\b(session_\w+)", pane, re.S):
                return m.group(1)
            for ask, yes in (("Trust this folder?", "Yes, I trust this folder"),
                             ("Upload this repository to Anthropic?", "Yes, upload it")):
                if ask in pane and str(folder) in pane and ask not in answered:
                    if re.search(r"❯\s*" + re.escape(yes), pane):
                        _tmux("send-keys", "-t", name, "Enter")
                        answered.add(ask)
                    else:
                        _tmux("send-keys", "-t", name, "Down")
                    break
        raise CannotRun("no cloud session was made: " + " ".join(pane.split())[-200:])
    finally:
        _tmux("kill-session", "-t", name)


def read_events(session: str, login: str, cwd: Path) -> tuple[str, float]:
    """The session's raw messages and what the reading cost (USD). A small model makes the one call; only the call's
    own output is used."""
    p = subprocess.run(
        ["claude", "-p", "--model", MODEL, "--output-format", "stream-json", "--verbose", "--allowedTools",
         "mcp__claude-code-remote__list_events", "ToolSearch", "--",
         f'Call the tool mcp__claude-code-remote__list_events once with session_id "{session}" and limit 40. '
         "Then stop with the word done."],
        capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL, env=_env(login), cwd=cwd)
    calls, text, cost = set(), "", 0.0
    for line in p.stdout.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") == "result":
            cost = float(d.get("total_cost_usd") or 0)
        for b in (d.get("message") or {}).get("content") or [] if d.get("type") in ("assistant", "user") else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and b.get("name", "").endswith("list_events") and b["input"].get("session_id") == session:
                calls.add(b["id"])
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in calls and not b.get("is_error"):
                c = b.get("content")
                text = c if isinstance(c, str) else "".join(x.get("text", "") for x in c or [])
    return text, cost


def parse_result(text: str, man: dict) -> dict | None:
    """The runner's result in the session's messages: from the output of `./run.py wait` only, complete, and for this
    commit, package and one-time number. Any other command in the session makes it worthless (CannotRun)."""
    blocks = re.split(r"(?m)^(?=\[)", text)
    found, cmd = None, ""
    for b in blocks:
        head, _, body = b.partition("\n")
        body = re.sub(r"(?m)^  ", "", body)
        if head.startswith("[Claude calls "):
            try:
                cmd = json.loads(body.strip()).get("command", "") if head.startswith("[Claude calls Bash ") else head
            except ValueError:
                cmd = body.strip()[:80]
            if cmd not in ("./run.py start", "./run.py wait"):
                raise CannotRun(f"the session ran something else: {cmd[:80]}")
        elif head.startswith("[tool output ") and cmd == "./run.py wait":
            n = re.escape(man["nonce"])
            if m := re.search(rf"^CLOUDRUN RESULT {n}\n(.*)\nCLOUDRUN END {n}$", body, re.S | re.M):
                with contextlib.suppress(ValueError):
                    found = json.loads(m.group(1))
    if found is None:
        return None
    for k in ("commit", "nonce", "job"):
        if found.get(k) != man[k]:
            raise CannotRun(f"the result's {k} is not this run's")
    if not found.get("fault") and (found.get("payload_sha256"), found.get("tree")) != (man["payload_sha256"], man["tree"]):
        raise CannotRun("the result is for another package")
    return found


# ---------------------------------------------------------------- the record

def _dir(root: Path) -> Path:
    d = state_dir(root) / "cloud"
    d.mkdir(parents=True, exist_ok=True)
    return d


def runs(root: Path) -> list[dict]:
    try:
        return json.loads((_dir(root) / "runs.json").read_text())
    except (OSError, ValueError):
        return []


def _put(root: Path, run: dict) -> None:
    with file_lock(_dir(root) / "runs.lock"):
        keep = [r for r in runs(root) if r["nonce"] != run["nonce"]]
        atomic_write(_dir(root) / "runs.json", json.dumps((keep + [run])[-60:], indent=1))


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def usage_problem(cfg: dict, login: str, now: float | None = None) -> str:
    """Why this login's limits keep the job here ("" = room). An unknown or old reading keeps it here too."""
    from agentrykit import capacity
    try:
        row = json.loads((capacity.home_state_dir() / "usage-cache.json").read_text()).get(login) or {}
    except (OSError, ValueError):
        row = {}
    now = now or time.time()
    if row.get("week") is None or now - float(row.get("at") or 0) > 3 * 3600:
        return "the login's usage is not known"
    for key, what in (("week", "weekly"), ("five", "5-hour")):
        cap = int(cfg_get(cfg, f"cloud.max_{key}_pct", 85))
        if int(row.get(key) or 0) >= cap:
            return f"the {what} limit is at {row[key]}% (cloud up to {cap}%)"
    return ""


def login_dir() -> str:
    return os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")


# ---------------------------------------------------------------- one job

def _begin(root: Path, cfg: dict, job: str, rec: dict, commit: str, login: str) -> dict:
    if why := host_problem(root, cfg_get(cfg, "cloud.github_owners", []), cfg_get(cfg, "cloud.own_root", "")):
        raise CannotRun(why)
    if not (check := rec["pack"].get("check", "")):
        raise CannotRun("the recipe names no [pack] check: a command that proves, on this machine, that the commit holds no real people's data")
    full = _git(root, "rev-parse", commit + "^{commit}").decode().strip()
    try:
        done = subprocess.run(["sh", "-c", check], cwd=root, env={**os.environ, "AK_COMMIT": full}, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=900).returncode
    except (OSError, subprocess.SubprocessError):
        done = "no answer"
    if done != 0:                                             # its output is not repeated: it may name people
        raise CannotRun(f"the project's own check says no for {full[:9]} (exit {done})")
    blob, man = pack(root, full, rec["pack"])
    mails = man.pop("mails")
    man.update(job=job, nonce=secrets.token_hex(8), payload_sha256=hashlib.sha256(blob).hexdigest(), setup=rec.get("setup", ""),
               steps=rec["steps"], report=rec.get("report", ""), env=rec.get("env", {}))
    folder = _dir(root) / f"up-{man['nonce']}"
    folder.mkdir(mode=0o700)
    run = {**{k: man[k] for k in ("commit", "tree", "job", "nonce", "payload_sha256", "masked", "left")}, "login": login, "state": "starting",
           "pid": os.getpid(), "at": time.time(), "cost": 0.0}
    _put(root, run)
    try:
        (folder / "payload.tgz").write_bytes(blob)
        (folder / "manifest.json").write_text(json.dumps({k: v for k, v in man.items() if k not in ("masked", "left")}))
        shutil.copy(Path(__file__).parent / "templates" / "cloud" / "run.py", folder / "run.py")
        (folder / "run.py").chmod(0o755)
        who = ["-c", "user.name=ci", "-c", "user.email=ci@example.com"]
        for a in (["init", "-q", "-b", f"cloud/{job}-{man['commit'][:9]}"], ["add", "-A"], [*who, "commit", "-qm", "cloud run"]):
            _git(folder, *a)
        check_packed(folder / "payload.tgz", man["payload_sha256"], mails, rec["pack"].get("own", []), rec["pack"].get("words", []))
        run.update(session=start_session(folder, login), state="running")
    except CannotRun as e:
        run.update(state="fault", why=str(e))
        raise
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        _put(root, run)
    return run


def _follow(root: Path, rec: dict, run: dict, *, sleep=time.sleep, reader=read_events) -> dict:
    """Wait for the run's result. CannotRun when it is past max_min or its login cannot read it three times."""
    first, last = run["at"] + 60 * float(rec.get("expect_min", 5)), run["at"] + 60 * float(rec.get("max_min", 60))
    misses = 0
    while True:
        sleep(max(5.0, first - time.time()) if time.time() < first else 90.0)
        try:
            text, cost = reader(run["session"], run["login"], _dir(root))
        except (OSError, subprocess.SubprocessError):
            text, cost = "", 0.0
        run["cost"] = round(run["cost"] + cost, 4)
        misses = 0 if text else misses + 1
        _put(root, run)
        if res := parse_result(text, run):
            return res
        if misses >= 3:
            raise CannotRun("its login cannot read the session any more")
        if time.time() > last:
            raise CannotRun(f"no result after {rec.get('max_min', 60)} min")


def execute(root: Path, cfg: dict, job: str, commit: str = "HEAD", *, login: str = "", follow=_follow, begin=_begin) -> dict:
    """The job's result for the commit: an earlier green one, a run already under way, or a new run. CannotRun: here."""
    if not cfg_get(cfg, "cloud.enabled", False):
        raise CannotRun("cloud.enabled is off")
    rec = recipe(root, job)
    if commit == "HEAD" and _git(root, "status", "--porcelain", "--untracked-files=no").strip():
        raise CannotRun("uncommitted changes")
    full = _git(root, "rev-parse", commit + "^{commit}").decode().strip()
    login = login or login_dir()
    with file_lock(_dir(root) / f"{job}-{full[:12]}.lock"):        # a second caller waits, then gets the first one's result
        mine = [r for r in runs(root) if (r["commit"], r["job"]) == (full, job)]
        if done := next((r for r in reversed(mine) if r["state"] == "green"), None):
            return done["result"]
        run = next((r for r in reversed(mine) if r["state"] == "running" and not _alive(r["pid"])), None)
        for attempt in (1, 2):
            if run:
                run["pid"] = os.getpid()
                _put(root, run)
            else:
                if why := usage_problem(cfg, login):
                    raise CannotRun(why)
                if sum(r["state"] in ("starting", "running") and _alive(r["pid"]) for r in runs(root)) >= int(cfg_get(cfg, "cloud.max_runs", 2)):
                    raise CannotRun("cloud.max_runs are under way")
                run = begin(root, cfg, job, rec, full, login)
            try:
                res = follow(root, rec, run)
            except CannotRun as e:
                run.update(state="given up", why=str(e), ended=time.time())
                _put(root, run)
                raise
            run.update(state="fault" if res.get("fault") else "green" if res.get("green") is True else "red",
                       why=res.get("fault", ""), ended=time.time(), result=res)
            _put(root, run)
            log_event(root, "cloud_run", job=job, commit=full, state=run["state"], secs=round(run["ended"] - run["at"]), cost=run["cost"])
            if not res.get("fault"):
                return res
            run = None                                              # the machine's fault: once more, then here
        raise CannotRun(f"the cloud machine failed twice ({res['fault']})")


def summary(res: dict) -> str:
    """The result in the shape test logs have, so what reads the local log can read this one."""
    out = [f"cloud run of {res['job']} on {res['commit'][:9]}: {'GREEN' if res['green'] else 'RED'} in {res['sec']}s"]
    out += [f"  {n} rc={s['rc']} {s['sec']}s" for n, s in res["steps"].items()]
    for r in res.get("red") or []:
        out += [f" FAIL  {r['file']} > {t}" for t in r["tests"]] + [f"   {r['why'][:300]}"]
    out += [f"--- end of {n}.log\n{t}" for n, t in (res.get("tails") or {}).items()]
    if "files" in res:
        ff = f"{res['failed_files']} failed | " if res["failed_files"] else ""
        ft = f"{res['failed']} failed | " if res["failed"] else ""
        out += [f" Test Files  {ff}{res['files'] - res['failed_files']} passed ({res['files']})",
                f"      Tests  {ft}{res['passed']} passed | {res['skipped']} skipped ({res['passed'] + res['failed'] + res['skipped']})"]
    return "\n".join(out)


def status_lines(root: Path) -> list[str]:
    """For `ak status`: what runs in the cloud now, and today's runs with their cost."""
    rs = runs(root)
    now = [r for r in rs if r["state"] in ("starting", "running") and _alive(r["pid"])]
    day = [r for r in rs if r["at"] > time.time() - 86400]
    if not day:
        return []
    n = collections.Counter(r["state"] for r in day)
    out = [f"cloud: {len(now)} running; last 24 h {', '.join(f'{v} {k}' for k, v in sorted(n.items()))}, reading them cost "
           f"${sum(r['cost'] for r in day):.2f}"]
    out += [f"  {r['job']} on {r['commit'][:9]}, {round((time.time() - r['at']) / 60)} min, {r.get('session', 'starting')}" for r in now]
    return out


def _cmd_run(a) -> int:
    top = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip() or ".")
    root = project_root()
    try:
        if top.resolve() != Path(root).resolve():     # a worktree: its own HEAD, the project's recipe and state
            if _git(top, "status", "--porcelain", "--untracked-files=no").strip():
                raise CannotRun("uncommitted changes")
            commit = _git(top, "rev-parse", "HEAD").decode().strip()
        else:
            commit = a.commit
        res = execute(root, load_config(root), a.job, commit)
    except (CannotRun, subprocess.CalledProcessError, OSError) as e:
        print(f"ak cloud: {a.job} is not done in the cloud, run it here: {e}", flush=True)
        return HERE
    print(summary(res), flush=True)
    return GREEN if res["green"] is True else RED


def _cmd_check(a) -> int:
    """What a package would hold that nobody looked at yet; --accept marks all of it as looked at."""
    root, hits = project_root(), []
    try:
        rec = recipe(root, a.job)
        cfg = load_config(root)
        why = host_problem(root, cfg_get(cfg, "cloud.github_owners", []), cfg_get(cfg, "cloud.own_root", ""))
        blob, man = pack(root, a.commit, rec["pack"], hits=hits)
    except CannotRun as e:
        print(f"ak cloud: {e}")
        return RED
    print(f"{man['commit'][:9]}: {len(blob) / 1e6:.1f} MB, {len(man['left'])} files stay home, {len(man['masked'])} masked"
          + (f"; REFUSED: {why}" if why else ""))
    for n, (k, f, i, v) in enumerate({h[0]: h for h in hits}.values()):
        print(f"  {f}:{i}: {' '.join(v.split())[:180]}")
    if a.accept and hits:
        with _seen_file(root).open("a") as fh:
            fh.write("".join(k + "\n" for k in sorted({h[0] for h in hits})))
        print("marked as looked at")
        return GREEN
    return RED if hits or why else GREEN


def _cmd_status(a) -> int:
    print("\n".join(status_lines(project_root())) or "no cloud runs in the last 24 h")
    return 0


def register(sub) -> None:
    p = sub.add_parser("cloud", help="run a heavy test job on Claude's cloud machines (an extra place, off by default)")
    ss = p.add_subparsers(dest="cloud_cmd", metavar="<run|check|status|example>")
    r = ss.add_parser("run", help="exit 0 green, 1 red, 75 not done there: run it here")
    r.add_argument("job", help="a [job.<name>] of .agentrykit/cloud.toml")
    r.add_argument("--commit", default="HEAD")
    r.set_defaults(func=_cmd_run)
    c = ss.add_parser("check", help="what a package would hold that nobody looked at yet (shows the values: for your own eyes)")
    c.add_argument("job")
    c.add_argument("--commit", default="HEAD")
    c.add_argument("--accept", action="store_true", help="mark all of it as looked at")
    c.set_defaults(func=_cmd_check)
    ss.add_parser("status", help="running and recent cloud runs, with cost").set_defaults(func=_cmd_status)
    ss.add_parser("example", help="print a cloud.toml to start from").set_defaults(func=lambda a: print(EXAMPLE) or 0)
    p.set_defaults(func=lambda a: (p.print_help(), 0)[1])
