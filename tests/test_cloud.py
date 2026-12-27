"""Cloud runs: only clean committed files leave, only the runner's own complete result counts, every job ends
in one place."""
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

from agentrykit import capacity, cloud
from agentrykit.cloud import CannotRun

RUNNER = Path(cloud.__file__).parent / "templates" / "cloud" / "run.py"
RECIPE = '[job.tests]\nsteps = [["tests", "true"]]\nreport = ""\n'


def git(root, *a):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *a], cwd=root, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("AGENTRYKIT_STATE_DIR", raising=False)
    monkeypatch.setattr(capacity, "home_state_dir", lambda: tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/login/a")
    r = tmp_path / "repo"
    (r / ".agentrykit").mkdir(parents=True)
    (r / ".agentrykit" / "config.toml").write_text('[project]\nname = "demo"\n[cloud]\nenabled = true\n')
    (r / ".agentrykit" / "cloud.toml").write_text(RECIPE)
    (r / "a.py").write_text("x = 1\n")
    git(r, "init", "-q", "-b", "main")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "one")
    usage(tmp_path)
    return r


def usage(tmp_path, week=10, five=10, at=None):
    (tmp_path / "usage-cache.json").write_text(json.dumps({"/login/a": {"week": week, "five": five, "at": at or time.time()}}))


CFG = {"cloud": {"enabled": True}}


def begin(starts, state="running"):
    def _b(root, cfg, job, rec, commit, login):
        run = {"commit": commit, "tree": "t", "job": job, "nonce": f"n{len(starts)}", "payload_sha256": "p", "login": login,
               "state": state, "pid": os.getpid(), "at": time.time(), "cost": 0.0, "session": f"session_{len(starts)}"}
        starts.append(run)
        cloud._put(root, run)
        return run
    return _b


def result(run, **kw):
    return {"commit": run["commit"], "tree": run["tree"], "job": run["job"], "nonce": run["nonce"],
            "payload_sha256": run["payload_sha256"], "green": True, "fault": "", "sec": 5, "steps": {}, **kw}


def session(run, body, cmd="./run.py wait"):
    out = "\n".join("  " + x for x in body.split("\n"))
    return (f'[message to Claude 2026-01-01 10:00 UTC]\n  Run\n\n[Claude calls Bash 2026-01-01 10:00 UTC]\n  '
            f'{json.dumps({"command": cmd})}\n\n[tool output 2026-01-01 10:01 UTC]\n{out}\n\n[no more pages]')


def wrap(run, res):
    return f"CLOUDRUN RESULT {run['nonce']}\n{json.dumps(res)}\nCLOUDRUN END {run['nonce']}"


# ---- what leaves

def test_the_package_is_the_commit_not_the_working_tree(repo):
    (repo / "a.py").write_text("x = 2\n")
    (repo / "secret.txt").write_text("not committed")
    blob, man = cloud.pack(repo, "HEAD", {})
    t = tarfile.open(fileobj=io.BytesIO(blob))
    assert t.extractfile("a.py").read() == b"x = 1\n"
    assert "secret.txt" not in t.getnames()
    assert man["commit"] == git(repo, "rev-parse", "HEAD") and man["tree"] == git(repo, "rev-parse", "HEAD^{tree}")


@pytest.mark.parametrize("name,text", [
    (".env", "A=1"), ("deep/.env.production", "A=1"), ("k.pem", "x"), ("k.jks", "x"),
    ("c.py", "k = 'AKIA" + "ABCDEFGHIJKLMNOP'"), ("c.py", "t = 'ghp_" + "a" * 36 + "'"),
    ("c.json", '{"private_key": "-' + '----BEGIN"}')])
def test_a_secret_stops_the_package_and_is_not_repeated(repo, name, text):
    (repo / name).parent.mkdir(exist_ok=True)
    (repo / name).write_text(text)
    git(repo, "add", "-Af")
    git(repo, "commit", "-qm", "two")
    with pytest.raises(CannotRun) as e:
        cloud.pack(repo, "HEAD", {})
    assert name in str(e.value) and "AKIA" not in str(e.value) and "ghp_" not in str(e.value)


def packed(repo, files, rules=None, tmp=None):
    for n, body in files.items():
        (repo / n).parent.mkdir(parents=True, exist_ok=True)
        (repo / n).write_text(body)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "two")
    blob, man = cloud.pack(repo, "HEAD", rules or {})
    t = tarfile.open(fileobj=io.BytesIO(blob))
    f = repo.parent / "payload.tgz"
    f.write_bytes(blob)
    return {n: t.extractfile(n).read().decode() for n in t.getnames() if t.getmember(n).isfile()}, man, f


def test_every_number_and_address_leaves_invented_the_same_everywhere(repo):
    t, man, f = packed(repo, {
        "a.ts": "p('+91 98123 45670'); q('9812345670'); r('09812345670'); s('8812345671'); v('+91 (98123) 45.670'); w('x_98123456701'); m('Asha.K+shop@gmail.com')\n",
        "b.md": "9812345670 7776000000 9999999999 1.9812345670 ashak@gmail.com hello@test-app.in a@b.co x@example.com\n"},
        {"own": ["test-app.in"]})
    both = t["a.ts"] + t["b.md"]
    assert "12345" not in both.replace("1.9812345670", "") and "sha" not in both.lower()
    new = t["b.md"].split()[0]
    assert new.startswith("90000") and f"'{new}'" in t["a.ts"] and f"'+91 {new[:5]} {new[5:]}'" in t["a.ts"] and f"'0{new}'" in t["a.ts"]
    assert "7776000000 9999999999 1.9812345670" in t["b.md"]                    # constants, not numbers of people
    one, two = t["a.ts"].split("m('")[1].split("'")[0], t["b.md"].split()[4]
    assert one.endswith("+shop@gmail.com") and one.split("+")[0].replace(".", "").lower() == two.split("@")[0]
    assert "hello@test-app.in a@b.co x@example.com" in t["b.md"] and man["masked"] == ["a.ts", "b.md"]
    cloud.check_packed(f, hashlib.sha256(f.read_bytes()).hexdigest(), man["mails"], ["test-app.in"])


def test_kotlin_code_that_looks_like_an_address_stays(repo):
    t, man, f = packed(repo, {"a.kt": "this@Draft.own.add(own)\n"})
    assert t["a.kt"] == "this@Draft.own.add(own)\n" and man["masked"] == []
    cloud.check_packed(f, hashlib.sha256(f.read_bytes()).hexdigest(), [], [])


def test_internal_notes_and_listed_names_stay_home(repo):
    t, man, _ = packed(repo, {"docs/deal.md": "x", "docs/api.md": "x", ".coord/n.md": "x", "old/people.js": "{ name: 'Asha Example' }",
                              "c.md": "Asha Example said"}, {"leave": ["docs/*", "old/*"], "keep": ["docs/api.md"], "people": ["old/people.js"]})
    assert "docs/api.md" in t and sorted(man["left"]) == [".coord/n.md", "docs/deal.md", "old/people.js"] and t["c.md"] == "Person 00 said"


def test_a_family_word_leaves_nowhere_neither_in_text_nor_in_file_names(repo):
    words = ["Nana", "Uncle"]
    t, man, f = packed(repo, {"web/nana/Uncle.kt": "val nanaPays = \"Nana, UNCLE\"  // Nanas\n", "a.md": "see web/nana/Uncle.kt\n"}, {"words": words})
    assert t["web/nqqa/Uqqqb.kt"] == "val nqqaPays = \"Nqqa, UQQQB\"  // Nqqas\n" and t["a.md"] == "see web/nqqa/Uqqqb.kt\n"
    sha = hashlib.sha256(f.read_bytes()).hexdigest()
    cloud.check_packed(f, sha, [], [], words)
    f.with_name("manifest.json").write_text('{"steps": ["test web/nana"]}')
    with pytest.raises(CannotRun, match="word that must not leave in manifest.json"):
        cloud.check_packed(f, sha, [], [], words)


@pytest.mark.parametrize("name,body", [("a.txt", b"by nAna"), ("web/nana/a", b"x"), ("a.png", b"\0 Nana")])
def test_a_family_word_left_in_the_packed_file_stops_it(repo, tmp_path, name, body):
    f = tmp_path / "p.tgz"
    with tarfile.open(f, "w:gz") as t:
        i = tarfile.TarInfo(name)
        i.size = len(body)
        t.addfile(i, io.BytesIO(body))
    with pytest.raises(CannotRun, match="word that must not leave"):
        cloud.check_packed(f, hashlib.sha256(f.read_bytes()).hexdigest(), [], [], ["Nana"])


def test_a_line_nobody_looked_at_stops_the_package(repo):
    with pytest.raises(CannotRun, match="not looked at yet.*m.md"):
        packed(repo, {"m.md": "Real Shop paid 2499\n"}, {"review": ["Real Shop.*\\d"]})
    hits = []
    cloud.pack(repo, "HEAD", {"review": ["Real Shop.*\\d"]}, hits=hits)
    (repo / ".agentrykit" / "cloud-reviewed.txt").write_text(hits[0][0] + "\n")
    cloud.pack(repo, "HEAD", {"review": ["Real Shop.*\\d"]})


@pytest.mark.parametrize("name,body,why", [
    ("a.txt", b"call 98123 45670", "not invented"), ("a.txt", b"asha@gmail.com", "address"), (".coord/a", b"x", "notes"),
    (".git/config", b"x", "history"), ("a.txt", b"id 12_9812345671x", "known real"), ("a.png", b"\0\1 9812345671 \0", "known real"),
    ("a.txt", b"98-1234-5671 (98) 12 34 56 71", "known real"), ("a.txt", b"Asha@Firm.co.in", "known real")])
def test_the_packed_file_is_checked_again_right_before_the_upload(repo, tmp_path, name, body, why):
    """Known real ones are compared by keyed fingerprint only."""
    key = "ab" * 32
    (tmp_path / "cloud-forbidden.json").write_text(json.dumps({"key": key, "marks": [cloud._finger(key, v) for v in ("9812345671", "asha@firm.co.in")]}))
    f = tmp_path / "p.tgz"
    with tarfile.open(f, "w:gz") as t:
        i = tarfile.TarInfo(name)
        i.size = len(body)
        t.addfile(i, io.BytesIO(body))
    with pytest.raises(CannotRun, match=why) as e:
        cloud.check_packed(f, hashlib.sha256(f.read_bytes()).hexdigest(), [], [])
    assert "98123" not in str(e.value) and "asha" not in str(e.value).lower()
    with pytest.raises(CannotRun, match="not the one"):
        cloud.check_packed(f, "0" * 64, [], [])


def test_a_hit_in_the_packed_file_stops_the_upload(repo, monkeypatch):
    git(repo, "remote", "add", "origin", "https://github.com/me/app.git")
    monkeypatch.setattr(cloud, "MOBILE", re.compile("(never)(never)"))            # as if the rule had missed it
    (repo / "a.txt").write_text("9812345671\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "two")
    cloud.forbidden_file().write_text(json.dumps({"key": "ab", "marks": [cloud._finger("ab", "9812345671")]}))
    monkeypatch.setattr(cloud, "start_session", lambda *a: pytest.fail("sent"))
    rec = cloud.recipe(repo, "tests")
    with pytest.raises(CannotRun, match="before the upload"):
        cloud._begin(repo, {"cloud": {"github_owners": ["me"]}}, "tests", {**rec, "pack": {"check": "true"}}, "HEAD", "/login/a")
    assert not list((cloud._dir(repo)).glob("up-*"))


@pytest.mark.parametrize("check,why", [("", "names no"), ("echo Asha; exit 3", "says no.*exit 3"),
                                       ('test "$AK_COMMIT" = other', "says no")])
def test_nothing_is_packed_before_the_projects_own_check_says_yes(repo, monkeypatch, check, why):
    git(repo, "remote", "add", "origin", "https://github.com/me/app.git")
    monkeypatch.setattr(cloud, "pack", lambda *a, **k: pytest.fail("packed"))
    with pytest.raises(CannotRun, match=why) as e:
        cloud._begin(repo, {"cloud": {"github_owners": ["me"]}}, "tests", {**cloud.recipe(repo, "tests"), "pack": {"check": check}}, "HEAD", "/l")
    assert "Asha" not in str(e.value)


# ---- what counts as a result

RUN = {"commit": "c", "tree": "t", "job": "tests", "nonce": "abc", "payload_sha256": "p"}


def test_only_the_runners_complete_result_counts():
    ok = wrap(RUN, result(RUN))
    assert cloud.parse_result(session(RUN, ok), RUN)["green"] is True
    assert cloud.parse_result(session(RUN, ok[:-20]), RUN) is None                       # cut off
    assert cloud.parse_result(session(RUN, "CLOUDRUN RUNNING tests"), RUN) is None
    assert cloud.parse_result(session(RUN, ok, cmd="./run.py start"), RUN) is None       # not from `wait`
    said = "[message from Claude 2026-01-01 10:02 UTC]\n" + "\n".join("  " + x for x in ok.split("\n"))
    assert cloud.parse_result(said, RUN) is None                                         # the model's words


@pytest.mark.parametrize("key", ["commit", "job", "tree", "payload_sha256", "nonce"])
def test_a_result_for_something_else_is_refused(key):
    with pytest.raises(CannotRun):
        cloud.parse_result(session(RUN, wrap(RUN, result(RUN, **{key: "other"}))), RUN)


def test_a_session_that_ran_another_command_is_worthless():
    with pytest.raises(CannotRun, match="something else"):
        cloud.parse_result(session(RUN, "ok", cmd="echo fixed > a.py") + "\n" + session(RUN, wrap(RUN, result(RUN))), RUN)


# ---- one place per job

def test_green_is_given_again_without_a_second_run(repo):
    starts = []
    kw = {"begin": begin(starts), "follow": lambda root, rec, run: result(run)}
    assert cloud.execute(repo, CFG, "tests", **kw)["green"]
    assert cloud.execute(repo, CFG, "tests", **kw)["green"]
    assert len(starts) == 1


def test_red_is_not_tried_again_by_itself(repo):
    starts = []
    res = cloud.execute(repo, CFG, "tests", begin=begin(starts), follow=lambda root, rec, run: result(run, green=False))
    assert res["green"] is False and len(starts) == 1 and cloud.runs(repo)[-1]["state"] == "red"


def test_a_machine_fault_is_tried_once_more_then_runs_here(repo):
    starts = []
    with pytest.raises(CannotRun, match="failed twice"):
        cloud.execute(repo, CFG, "tests", begin=begin(starts), follow=lambda root, rec, run: result(run, green=False, fault="setup"))
    assert len(starts) == 2


def test_the_login_goes_away_mid_run_the_job_comes_back_and_a_late_result_is_ignored(repo):
    starts, now = [], [0.0]
    with pytest.raises(CannotRun, match="cannot read"):
        cloud.execute(repo, CFG, "tests", begin=begin(starts), follow=lambda root, rec, run: cloud._follow(
            root, rec, run, sleep=lambda s: now.append(s), reader=lambda *a: ("", 0.0)))
    assert cloud.runs(repo)[-1]["state"] == "given up" and len(starts) == 1
    again = cloud.execute(repo, CFG, "tests", begin=begin(starts), follow=lambda root, rec, run: result(run))
    assert again["nonce"] == "n1"                  # the new run's, not the abandoned one's
    with pytest.raises(CannotRun):
        cloud.parse_result(session(starts[1], wrap(starts[1], result(starts[0]))), starts[1])


def test_the_run_is_read_with_the_login_that_started_it(repo, monkeypatch):
    starts, seen = [], []

    def follow(root, rec, run):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/login/b")     # another one is set meanwhile
        return cloud._follow(root, rec, run, sleep=lambda s: None, reader=lambda s, login, cwd: (
            seen.append(login) or session(run, wrap(run, result(run))), 0.01))
    assert cloud.execute(repo, CFG, "tests", begin=begin(starts), follow=follow)["green"]
    assert seen == ["/login/a"] and cloud.runs(repo)[-1]["cost"] == 0.01


def test_a_run_whose_caller_died_is_taken_over(repo):
    starts = []
    run = begin(starts)(repo, CFG, "tests", {}, git(repo, "rev-parse", "HEAD"), "/login/a")
    dead = subprocess.Popen(["true"])
    dead.wait()
    cloud._put(repo, {**run, "pid": dead.pid})
    assert cloud.execute(repo, CFG, "tests", begin=begin(starts), follow=lambda root, rec, r: result(r))["nonce"] == "n0"
    assert len(starts) == 1


@pytest.mark.parametrize("kw,why", [({"week": 90}, "weekly"), ({"five": 95}, "5-hour"), ({"at": 1.0}, "not known")])
def test_near_a_limit_or_unknown_the_job_stays_here(repo, tmp_path, kw, why):
    usage(tmp_path, **kw)
    with pytest.raises(CannotRun, match=why):
        cloud.execute(repo, CFG, "tests", begin=None)


def test_off_and_uncommitted_changes_stay_here(repo):
    with pytest.raises(CannotRun, match="off"):
        cloud.execute(repo, {}, "tests")
    (repo / "a.py").write_text("x = 3\n")
    with pytest.raises(CannotRun, match="uncommitted"):
        cloud.execute(repo, CFG, "tests")


def test_status_shows_runs_and_cost(repo):
    begin([])(repo, CFG, "tests", {}, "c" * 40, "/login/a")
    text = "\n".join(cloud.status_lines(repo))
    assert "1 running" in text and "$0.00" in text and "ccccccccc" in text


# ---- the runner itself, on this machine

def runner(tmp_path, steps, report="", files=None, sha=None):
    up, w = tmp_path / "up", tmp_path / "work"
    up.mkdir()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for n, body in (files or {"a.txt": "a"}).items():
            i = tarfile.TarInfo(n)
            i.size = len(body)
            t.addfile(i, io.BytesIO(body.encode()))
    (up / "payload.tgz").write_bytes(buf.getvalue())
    man = {**RUN, "payload_sha256": sha or hashlib.sha256(buf.getvalue()).hexdigest(), "steps": steps, "report": report, "unsealed": True}
    (up / "manifest.json").write_text(json.dumps(man))
    env = {**os.environ, "CLOUDRUN_DIR": str(w), "CLOUDRUN_WAIT": "60"}
    run = lambda v: subprocess.run([sys.executable, str(up / "run.py"), v], env=env, capture_output=True, text=True).stdout  # noqa: E731
    (up / "run.py").write_text(RUNNER.read_text())
    assert "started" in run("start")
    return cloud.parse_result(session(man, run("wait").strip()), man)


JUNIT = '<testsuite><testcase classname="t.a" name="ok"/><testcase classname="t.b" name="bad">%s</testcase></testsuite>'


@pytest.mark.skipif(sys.platform != "linux", reason="the cloud machines are Linux")
def test_the_runner_green_red_missing_report_and_wrong_package(tmp_path):
    def go(n, *a, **kw):
        d = tmp_path / n
        d.mkdir()
        return runner(d, *a, **kw)
    good = go("1", [["t", "true"]], "r.xml", {"r.xml": JUNIT % ""})
    assert good["green"] and (good["passed"], good["failed"], good["files"]) == (2, 0, 2)
    red = go("2", [["t", "true"]], "r.xml", {"r.xml": JUNIT % '<failure message="no"/>'})     # exit 0 but a failed test
    assert not red["green"] and red["red"][0]["tests"] == ["bad"] and not red["fault"]
    assert " FAIL  t.b > bad" in cloud.summary(red)
    assert not go("3", [["t", "true"]], "r.xml")["green"]                                     # no report
    assert not go("4", [["t", "false"]])["green"]
    assert go("5", [["t", "true"]], sha="0" * 64)["fault"] == "payload"
    assert go("6", [["t", "exit 137"]])["fault"] == "out of memory"                           # killed: the machine, not the code


@pytest.mark.parametrize("urls,ok", [
    (["https://github.com/me/app.git"], True), (["git@github.com:Me/app.git"], True), ([], False),
    (["git@gitlab.example.com:group/app.git"], False), (["https://github.com/other/app.git"], False),
    (["https://github.com/me/app.git", "https://gitlab.example.com/g/app.git"], False),
    (["https://github.com.example.com/me/app.git"], False), (["https://me@gitlab.example.com/github.com/me/app.git"], False),
    (["/srv/git/app.git"], False)])
def test_only_code_on_an_allowed_github_account_leaves(repo, urls, ok):
    for i, u in enumerate(urls):
        git(repo, "remote", "add", f"r{i}", u)
    assert (cloud.host_problem(repo, ["me"]) == "") is ok
    assert cloud.host_problem(repo, []) != ""


def test_without_a_remote_only_the_repository_with_the_named_first_commit_leaves(repo):
    first = git(repo, "rev-list", "--max-parents=0", "HEAD")
    assert cloud.host_problem(repo, [], first) == ""
    assert "cloud.own_root" in cloud.host_problem(repo, ["me"], "0" * 40) and cloud.host_problem(repo, ["me"], "")
    here = git(repo, "branch", "--show-current")
    git(repo, "checkout", "-q", "--orphan", "grafted")                       # another project's history came in
    git(repo, "commit", "-q", "--allow-empty", "-m", "theirs")
    git(repo, "checkout", "-q", here)
    assert cloud.host_problem(repo, [], first) != ""


def test_a_company_remote_is_refused_even_with_the_named_first_commit(repo):
    first = git(repo, "rev-list", "--max-parents=0", "HEAD")
    git(repo, "remote", "add", "origin", "git@gitlab.example.com:group/app.git")
    assert "never leaves" in cloud.host_problem(repo, ["me"], first)


def test_a_refused_host_stops_before_anything_is_packed(repo, monkeypatch):
    git(repo, "remote", "add", "origin", "git@gitlab.example.com:group/app.git")
    monkeypatch.setattr(cloud, "pack", lambda *a: pytest.fail("packed"))
    monkeypatch.setattr(cloud, "start_session", lambda *a: pytest.fail("sent"))
    with pytest.raises(CannotRun, match="never leaves"):
        cloud._begin(repo, {"cloud": {"github_owners": ["me"]}}, "tests", cloud.recipe(repo, "tests"), "HEAD", "/login/a")
