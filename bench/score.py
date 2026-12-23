#!/usr/bin/env python3
"""Score one finished run: gate on the result tree, hidden acceptance check, diff stats.

    python3 score.py <task-id> <repo-dir> <base-sha> [ref]      ref = what to score (default: working tree)
Prints one JSON line.
"""
import json, re, shutil, subprocess, sys, tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHECK = {"fix-1": "check_fix_1.py", "fix-2": "check_fix_2.py", "feat-1": "check_feat_1.py",
         "feat-2": "check_feat_2.py", "refactor": "check_refactor.py"}


def sh(cmd, cwd, **kw):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=300, **kw)


def tests_pass(d: Path) -> tuple[bool, int]:
    r = sh(["python3", "-m", "unittest", "discover", "-s", "tests", "-t", "."], d)
    m = re.search(r"Ran (\d+) test", r.stderr)
    return r.returncode == 0, int(m.group(1)) if m else 0


def main():
    task, repo, base = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
    ref = sys.argv[4] if len(sys.argv) > 4 else None
    with tempfile.TemporaryDirectory() as t:
        d = Path(t) / "s"
        if ref:
            sh(["git", "worktree", "add", "-q", "--detach", str(d), ref], repo)
        else:
            shutil.copytree(repo, d, ignore=shutil.ignore_patterns(".git", "__pycache__", ".claude", ".agentrykit"))
        gate, ntests = tests_pass(d)
        out = {"task": task, "gate": gate, "tests": ntests}
        if task in CHECK:
            shutil.copy(HERE / "checks" / CHECK[task], d / "tests" / "test_zz_hidden.py")
            r = sh(["python3", "-m", "unittest", "tests.test_zz_hidden", "-v"], d)
            out["hidden"] = r.returncode == 0
            ran = re.search(r"Ran (\d+) test", r.stderr)
            bad = sum(int(x) for x in re.findall(r"(?:failures|errors)=(\d+)", r.stderr))
            n = int(ran.group(1)) if ran else 0
            out["hidden_detail"] = f"{n - bad}/{n} ok" if ran else "did not run"
        else:
            sys.path.insert(0, str(HERE / "checks"))
            from mutants import MUTANTS
            src = d / "tally" / "recurring.py"
            orig = src.read_text()
            has = (d / "tests" / "test_recurring.py").is_file()
            killed = []
            for name, old, new in MUTANTS:
                assert old in orig, name
                src.write_text(orig.replace(old, new, 1))
                r = sh(["python3", "-m", "unittest", "tests.test_recurring"], d) if has else None
                if r is not None and r.returncode != 0:
                    killed.append(name)
            src.write_text(orig)
            out["hidden"] = has and len(killed) >= 8
            out["hidden_detail"] = f"{len(killed)}/{len(MUTANTS)} mutants killed"
        if ref:
            sh(["git", "worktree", "remove", "--force", str(d)], repo)
    diff_ref = ref or None
    r = sh(["git", "diff", "--shortstat", base] + ([diff_ref] if diff_ref else []) + ["--", ".", ":!.agentrykit", ":!.claude"], repo)
    out["diffstat"] = r.stdout.strip()
    print(json.dumps(out))


if __name__ == "__main__":
    main()
