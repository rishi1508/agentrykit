#!/usr/bin/env python3
"""Tokens and $ for each run, from Claude Code transcripts, with the kit's own counter (agentrykit.tokens).

    python3 bench/tally_tokens.py <runs-dir> [account-dir]     -> one JSON line per <mode>-<task> run
A run's transcripts are the project dirs whose slug starts with the run's repo path or its state dir
(AgentryKit worktrees live there). Sub-agents are included.
"""
import json, os, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agentrykit import tokens as T  # noqa: E402

R = Path(sys.argv[1]).resolve()
acct = Path(os.path.expanduser(sys.argv[2] if len(sys.argv) > 2 else os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")))
proj = [d for d in (acct / "projects").iterdir() if d.is_dir()]
for res in sorted(R.glob("*.result.json")):
    run = json.loads(res.read_text())
    prefixes = [T.slug(R / f"{run['mode']}-{run['task']}")]
    if run["mode"] == "a":
        prefixes.append(T.slug(R / f"s-{run['task']}"))
    dirs = [d for d in proj if any(d.name == p or d.name.startswith(p + "-") for p in prefixes)]
    recs = T.scan(dirs)
    tot = {f: sum(r[f] for r in recs) for f in T.FIELDS}
    first = [r["first_ctx"] for r in recs if r["first_ctx"] is not None and not r["subagent"]]
    print(json.dumps({"run": f"{run['mode']}-{run['task']}", "calls": len(recs),
                      "sessions": len({r['session'] for r in recs}),
                      "subagent_calls": sum(r["subagent"] for r in recs),
                      "first_ctx": first[0] if first else None, **tot,
                      "total": sum(tot.values()), "usd": round(sum(r["usd"] for r in recs), 4),
                      "models": sorted({r["model"] for r in recs})}))
