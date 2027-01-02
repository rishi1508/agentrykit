"""PostToolUse hook of worker chats: a very long shell output reaches the chat shortened.

A chat reads its whole context again with every call, so a long file or diff printed once is paid for many times. Over
`launch.output_limit` characters (set at the chat's start as AGENTRYKIT_OUTPUT_LIMIT) the chat sees the beginning and the
end, and between them one line that says it was cut, how long it was and which file holds all of it.

Never cut: a diff that a reader sees, i.e. a sub-agent, or a chat whose role or ticket is a review (`full_diffs`,
AGENTRYKIT_FULL_DIFFS): a missed line there costs more than the tokens. Any problem here leaves the output as it was.
Standard library only, run with -I: it starts once per shell command.
"""
import json
import os
import re
import sys

DIFF = re.compile(r"\bgit\b[^;|&\n]*\b(?:diff|show|log|blame|format-patch|range-diff)\b|\bdiff\b|\.(?:diff|patch)\b")
REVIEW = re.compile(r"\b(?:re-?view(?:er|s|ed|ing)?|read(?:er|ing)?|audit(?:or)?|qa|check(?:er)?|security|privacy|money|"
                    r"payments?|sign-?in|log-?in|delet(?:e|es|ion|ing))\b", re.I)


def full_diffs(role: str, title: str) -> bool:
    return bool(REVIEW.search(f"{role} {title}"))


def shorten(text: str, limit: int, where: str) -> str:
    """The first 60 % and the last 40 % of `limit`, at line ends where there is one near."""
    head, tail = text[:limit * 6 // 10], text[-(limit * 4 // 10):]
    at = head.rfind("\n")
    head = head[:at + 1] if at > len(head) // 2 else head + "\n"
    at = tail.find("\n")
    tail = tail[at + 1:] if 0 <= at < len(tail) // 2 else tail
    return (f"{head}\n[OUTPUT CUT by the kit: {len(text):,} characters in all, {len(text) - len(head) - len(tail):,} left "
            f"out here. Full text: {where} (read the part you need: Read with offset and limit, or grep)]\n\n{tail}")


def cut(d: dict, env) -> dict | None:
    """The changed tool result, None = leave it."""
    limit = int(env.get("AGENTRYKIT_OUTPUT_LIMIT") or 0)
    r = d.get("tool_response")
    if limit <= 0 or d.get("tool_name") != "Bash" or not isinstance(r, dict) or r.get("isImage"):
        return None
    out = r.get("stdout")
    if not isinstance(out, str) or len(out) <= limit:
        return None
    reader = d.get("agent_id") or env.get("AGENTRYKIT_FULL_DIFFS")
    if reader and DIFF.search(str((d.get("tool_input") or {}).get("command", ""))):
        return None
    where = r.get("persistedOutputPath")
    if where:                   # over Claude Code's own limit: `stdout` holds only its beginning, the file all of it
        with open(where, errors="replace") as f:
            out = f.read()
    else:                       # beside Claude Code's own saved outputs, which it clears itself
        folder = os.path.join(d["transcript_path"].removesuffix(".jsonl"), "tool-results")
        os.makedirs(folder, mode=0o700, exist_ok=True)
        where = os.path.join(folder, "full-" + re.sub(r"\W", "", str(d["tool_use_id"])) + ".txt")
        with open(os.open(where, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(out)
    return {**{k: v for k, v in r.items() if not k.startswith("persistedOutput")}, "stdout": shorten(out, limit, where)}


def main() -> int:
    try:
        new = cut(json.load(sys.stdin), os.environ)
        if new:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": new}}))
    except Exception:  # noqa: BLE001 - the chat then sees the whole output, as without this hook
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
