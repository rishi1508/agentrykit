"""A fake `tmux` (plus a fake claude behind it) for the machine ticker's integration test.

State in $FAKE_TMUX_STATE (JSON): sessions -> windows -> panes. Only the verbs the kit uses are known.
The fake claude: a top-chat pane (its command runs `agentrykit launch`) "answers" every line typed into
it by appending to a transcript under $CLAUDE_CONFIG_DIR/projects/<slug of its -c dir>/, and `/exit`
ends it: its pane goes, the board pane beside it stays (as with real tmux).
"""
import json
import os
import re
import sys
from pathlib import Path

STATE = Path(os.environ["FAKE_TMUX_STATE"])


def load():
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {"sessions": {}, "n": 0, "log": []}


def save(st):
    STATE.write_text(json.dumps(st, indent=1))


def opt(args, flag, default=None):
    return args[args.index(flag) + 1] if flag in args else default


def find_pane(st, target):
    """(session, window, pane) for '%id', '@id', '=sess:win.0' or '=sess'."""
    for sn, s in st["sessions"].items():
        for w in s["windows"]:
            for i, p in enumerate(w["panes"]):
                if target in (p["id"], w["id"]) or (target.startswith("=") and (
                        target in (f"={sn}:{w['name']}.{i}", f"={sn}:{w['name']}") or target == f"={sn}")):
                    return sn, w, p
    return None, None, None


def fmt(text, sn, w, p):
    vals = {"session_name": sn or "", "pane_id": p["id"], "pane_pid": "1", "window_name": w["name"], "window_id": w["id"],
            "pane_in_mode": "1" if p.get("mode") else "0", "pane_dead": "0",
            "pane_start_command": p.get("cmd") or ("python -m agentrykit launch top --here" if p.get("claude") else "python -m agentrykit board list")}
    vals.update(p.get("opts", {}))             # pane user options (@ak_idle, ...)
    return re.sub(r"#\{([^}]*)\}", lambda m: vals.get(m.group(1), ""), text)


def new_pane(st, args):
    st["n"] += 1
    return {"id": f"%{st['n']}", "cwd": opt(args, "-c", ""), "claude": "launch" in args,
            "cmd": " ".join(args[args.index("-m"):]) if "-m" in args else ""}


def transcript(cwd):
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(Path(cwd).resolve()))
    d = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / slug
    d.mkdir(parents=True, exist_ok=True)
    return d / "fake.jsonl"


def main(argv):
    st = load()
    if argv and argv[0] == "-u":                # launch.tmux always asks for UTF-8; the real tmux takes it
        argv = argv[1:]
    verb, args = argv[0], argv[1:]
    st["log"].append(argv)
    rc, out = 0, ""
    if verb == "has-session":
        rc = 0 if opt(args, "-t", "=")[1:] in st["sessions"] else 1
    elif verb == "list-windows":
        s = st["sessions"].get(opt(args, "-t", "=")[1:])
        rc, out = (1, "") if s is None else (0, "\n".join(w["name"] for w in s["windows"]))
    elif verb in ("new-session", "new-window"):
        sn = opt(args, "-s") if verb == "new-session" else opt(args, "-t").lstrip("=").split(":")[0]
        if verb == "new-session":
            st["sessions"][sn] = {"windows": []}
        st["n"] += 1
        w = {"id": f"@{st['n']}", "name": opt(args, "-n", "w"), "panes": [new_pane(st, args)]}
        if "-a" in args:                       # -a -t =s:^ : right after the first window
            st["sessions"][sn]["windows"].insert(1, w)
        else:
            st["sessions"][sn]["windows"].append(w)
        if "-P" in args:
            out = fmt(opt(args, "-F", "#{pane_id}"), sn, w, w["panes"][0])
    elif verb == "split-window":
        sn, w, _ = find_pane(st, opt(args, "-t"))
        w["panes"].append(new_pane(st, args))
        if "-P" in args:
            out = fmt(opt(args, "-F", "#{pane_id}"), sn, w, w["panes"][-1])
    elif verb == "set-option" and "-p" in args:   # a pane's user option (the idle role-tab mark)
        sn, w, p = find_pane(st, opt(args, "-t"))
        if p is not None:
            p.setdefault("opts", {})[args[-2]] = args[-1]
    elif verb == "list-clients":                # no client attached: nobody types here
        pass
    elif verb in ("select-window", "select-pane"):
        pass
    elif verb == "display-message":
        sn, w, p = find_pane(st, opt(args, "-t"))
        rc, out = (1, "") if p is None else (0, fmt(args[-1], sn, w, p))
    elif verb == "list-panes":
        s = st["sessions"].get(opt(args, "-t", "=")[1:], {"windows": []})
        out = "\n".join(fmt(opt(args, "-F"), None, w, p) for w in s["windows"] for p in w["panes"])
    elif verb == "capture-pane":            # a chat's screen: the input line between two rules, then the footer
        sn, w, p = find_pane(st, opt(args, "-t"))
        if p is None:
            rc = 1
        elif p.get("claude"):
            rule = "\u2500" * 40
            out = "\n".join((["\u2736 Working\u2026 (2m 16s \u00b7 \u2193 9.7k tokens)", ""] if p.get("busy") else [])
                            + [rule, "\u276f\u00a0" + p.get("draft", ""), rule,
                               "  bypass permissions on" + (" \u00b7 esc to interrupt" if p.get("busy") else "")])
        else:
            out = "T-1 [new] something"
    elif verb == "send-keys":
        sn, w, p = find_pane(st, opt(args, "-t"))
        if p is None:
            rc = 1
        elif "-l" in args:                   # typed keys land on the input line; Enter submits them
            text = args[args.index("-l") + 1]
            p.setdefault("typed", []).append(text)
            p["draft"] = p.get("draft", "") + text
        elif args[-1] == "BSpace":
            p["draft"] = p.get("draft", "")[:-int(opt(args, "-N", "1"))]
        elif args[-1] == "Enter":
            text, p["draft"] = p.get("draft", ""), ""
            if p.get("claude") and text:
                if text == "/exit":
                    w["panes"].remove(p)
                else:
                    with transcript(p["cwd"]).open("a") as fh:
                        fh.write(json.dumps({"type": "assistant", "text": f"ok: {text}"}) + "\n")
    elif verb == "kill-window":
        for sn, s in list(st["sessions"].items()):
            s["windows"] = [w for w in s["windows"] if w["id"] != opt(args, "-t")]
            if not s["windows"]:
                del st["sessions"][sn]
    elif verb == "kill-pane":
        sn, w, p = find_pane(st, opt(args, "-t"))
        if p is None:
            rc = 1
        else:
            w["panes"].remove(p)
    elif verb == "kill-session":
        st["sessions"].pop(opt(args, "-t", "=")[1:], None)
    else:
        rc = 1
        out = f"fake tmux: unknown verb {verb}"
    save(st)
    if out:
        print(out)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
