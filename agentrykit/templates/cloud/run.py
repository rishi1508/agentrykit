#!/usr/bin/env python3
"""The fixed runner of a cloud test run (agentrykit/cloud.py). `start` begins the job detached, `wait` blocks for at
most 9 minutes and prints the state or result.json. The steps come from manifest.json; they run without network and
with none of the session's variables. A step that did not run, or a report that is missing, is never green."""
import glob, hashlib, json, os, re, subprocess, sys, time
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
W = os.environ.get("CLOUDRUN_DIR", "/work")
TREE, LOG, RESULT = f"{W}/tree", f"{W}/log", f"{W}/result.json"
M = json.load(open(f"{HERE}/manifest.json"))
BASE = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "/root"), **M.get("env", {})}
NET = ("HTTPS_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS", "JAVA_TOOL_OPTIONS", "JAVA_HOME", "PIP_CERT", "SSL_CERT_FILE")
MACHINE = ("payload", "setup", "no-network")          # a failure here is the machine's, not the code's


def sh(name, cmd, *, net=False, cwd=TREE):
    """Run one step, keep its exit code, seconds and log."""
    open(f"{W}/phase", "w").write(name)
    env = {**BASE, **({k: os.environ[k] for k in NET if k in os.environ} if net else
                      {k: os.environ[k] for k in ("JAVA_HOME",) if k in os.environ})}
    argv = ["bash", "-c", cmd] if net or M.get("unsealed") else ["unshare", "-n", sys.executable, os.path.abspath(__file__), "sealed", cmd]
    t = time.time()
    with open(f"{LOG}/{name}.log", "w") as fh:
        rc = subprocess.run(argv, cwd=cwd, env=env, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL).returncode
    return {"rc": rc, "sec": round(time.time() - t)}


def sealed(cmd):
    """Inside the new network namespace: bring up its loopback (tests serve on 127.0.0.1), then become the command."""
    import fcntl, socket, struct
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:         # SIOCGIFFLAGS, SIOCSIFFLAGS; IFF_UP = 1
        flags = struct.unpack("16sh14x", fcntl.ioctl(s, 0x8913, struct.pack("16sh14x", b"lo", 0)))[1]
        fcntl.ioctl(s, 0x8914, struct.pack("16sh14x", b"lo", flags | 1))
    os.execvp("bash", ["bash", "-c", cmd])


def killed():
    """How many processes the machine killed for lack of memory so far (0 when it does not say)."""
    try:
        return int(dict(x.split() for x in open("/sys/fs/cgroup/memory.events")).get("oom_kill", 0))
    except (OSError, ValueError):
        return 0


def plain(s, n):
    return re.sub(r"\x1b\[[0-9;]*m", "", s or "")[-n:]


def report():
    """{file: [passed, failed, skipped, [failed names], why]} from the test tool's own report file."""
    files = {}
    if M["report"] == "vitest":
        d = json.load(open(f"{W}/report.json"))
        for f in d["testResults"]:
            a, name = f["assertionResults"], f["name"].split(f"{TREE}/")[-1]
            bad = [x["fullName"][:160] for x in a if x["status"] == "failed"]
            why = f.get("message") or next((x["failureMessages"][0] for x in a if x["status"] == "failed" and x.get("failureMessages")), "")
            if f["status"] == "failed" and not bad:
                bad = ["(the file did not run)"]
            ok = sum(x["status"] == "passed" for x in a)
            files[name] = [ok, len(bad), max(0, len(a) - ok - len(bad)), bad, plain(why, 300)]
    elif M["report"]:                                   # JUnit XML: pytest, Gradle
        found = [p for g in M["report"].split() for p in glob.glob(g if g.startswith("/") else f"{TREE}/{g}", recursive=True)]
        for p in found:
            for c in ET.parse(p).getroot().iter("testcase"):
                r = files.setdefault(c.get("classname") or "?", [0, 0, 0, [], ""])
                bad = c.find("failure") if c.find("failure") is not None else c.find("error")
                if bad is not None:
                    r[1] += 1; r[3].append((c.get("name") or "")[:160]); r[4] = r[4] or plain(bad.get("message") or bad.text, 300)
                else:
                    r[2 if c.find("skipped") is not None else 0] += 1
        if not found:
            raise OSError("no report file")
    return files


def job():
    t0, steps, oom = time.time(), {}, killed()
    pay = f"{HERE}/payload.tgz"
    todo = [("payload", f"echo '{M['payload_sha256']}  {pay}' | sha256sum -c && tar xzf {pay} && git init -q && git add -A && "
             "git -c user.name=ci -c user.email=ci@localhost commit -qm payload", True)]
    todo += [("setup", M["setup"], True)] if M.get("setup") else []
    if not M.get("unsealed"):
        todo += [("no-network", "! curl -s -m 5 -o /dev/null https://registry.npmjs.org/ && ! curl -s -m 5 -o /dev/null https://pypi.org/", False)]
    fault = ""
    for n, c, net in todo:
        steps[n] = sh(n, c, net=net)
        if steps[n]["rc"]:
            fault = n
            break
    if not fault:
        for n, c in M["steps"]:
            steps[n] = sh(n, c.replace("{report}", f"{W}/report"))
    out = {k: M[k] for k in ("commit", "tree", "job", "payload_sha256", "nonce")}
    out.update(steps=steps, sec=round(time.time() - t0), cpus=os.cpu_count(), fault=fault)
    red = []
    if not fault and M["report"]:
        try:
            f = report()
            red = [{"file": k, "tests": v[3][:6], "why": v[4]} for k, v in sorted(f.items()) if v[1]]
            out.update(files=len(f), passed=sum(v[0] for v in f.values()), failed=sum(v[1] for v in f.values()),
                       skipped=sum(v[2] for v in f.values()), failed_files=len(red),
                       files_sha256=hashlib.sha256("\n".join(f"{k} {v[0]} {v[1]}" for k, v in sorted(f.items())).encode()).hexdigest())
        except (OSError, ValueError, KeyError, ET.ParseError) as e:
            out["report_missing"] = repr(e)[:200]
    out["green"] = bool(not fault and all(steps.get(n, {}).get("rc", 1) == 0 for n, _ in M["steps"]) and not red
                        and (not M["report"] or out.get("passed", 0) > 0))
    if not out["green"] and not fault and (killed() > oom or any(s["rc"] in (137, -9) for s in steps.values())):
        out["fault"] = "out of memory"                  # the machine was too small for it: says nothing about the code
    if not out["green"]:
        out["tails"] = {n: plain(open(f"{LOG}/{n}.log", errors="replace").read(), 900) for n, s in steps.items() if s["rc"]}
        out["red"] = red[:25]
    return out


def main(verb):
    if verb == "start":
        if os.path.exists(f"{W}/started"):
            return print("CLOUDRUN already started")
        os.makedirs(TREE, exist_ok=True); os.makedirs(LOG, exist_ok=True)
        open(f"{W}/started", "w").write(str(time.time()))
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "job"], start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=open(f"{LOG}/job.log", "w"), stderr=subprocess.STDOUT)
        print("CLOUDRUN started", M["nonce"])
    elif verb == "wait":
        end = time.time() + float(os.environ.get("CLOUDRUN_WAIT", 540))
        while time.time() < end and not os.path.exists(RESULT):
            time.sleep(2)
        if os.path.exists(RESULT):
            print(f"CLOUDRUN RESULT {M['nonce']}\n{open(RESULT).read()}\nCLOUDRUN END {M['nonce']}")
        else:
            print("CLOUDRUN RUNNING", open(f"{W}/phase").read() if os.path.exists(f"{W}/phase") else "")
    elif verb == "sealed":
        sealed(sys.argv[2])
    elif verb == "job":
        try:
            out = job()
        except Exception as e:  # noqa: BLE001  the runner broke: the machine's fault, never green
            out = {"nonce": M["nonce"], "commit": M["commit"], "job": M["job"], "green": False, "fault": f"runner: {e!r}"[:300]}
        open(RESULT + ".tmp", "w").write(json.dumps(out)); os.replace(RESULT + ".tmp", RESULT)


main(sys.argv[1] if len(sys.argv) > 1 else "")
