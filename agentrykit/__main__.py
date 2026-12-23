import sys

if sys.argv[1:3] == ["guard", "hook"]:
    # the hook path loads the guard alone: no cli, no plugins, nothing a chat could have changed
    from agentrykit import guard
    raise SystemExit(guard.hook_main())
if sys.argv[1:2] == ["_entry"]:
    # sudo's root-owned entry, as ak-agent: no cli either; it only asks akd for its launch and execs claude
    from agentrykit import agent_entry
    raise SystemExit(agent_entry.main(sys.argv[2:]))
if sys.argv[1:3] == ["cockpit", "tick"]:
    # the bar's #() job: at nice 10, and at most once per 5 s however often tmux redraws the bar
    import contextlib
    import os
    from agentrykit import cockpitbar
    with contextlib.suppress(OSError):
        os.nice(max(0, cockpitbar.TICK_NICE - os.nice(0)))
    if not cockpitbar.tick_due(sys.argv[3] if len(sys.argv) > 3 else ""):
        raise SystemExit(0)
from agentrykit.cli import main
raise SystemExit(main())
