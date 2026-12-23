"""Fixture: a plugin with a switch, a time, a table and commands, for the settings screen."""
from pathlib import Path

from agentrykit.config import Field


def register(api):
    api.config_schema({
        "lights.enabled": Field("bool", False, "Lights on in the evening"),
        "lights.start": Field("str", "00:30", "When they go on (HH:MM)"),
        "desk": Field("tables", [], "the desks", item={"name": Field("str", "", "name")}),
    })
    api.command(_cli)


def _ran(ctx, what):
    Path(ctx.state_dir).mkdir(parents=True, exist_ok=True)
    with open(Path(ctx.state_dir) / "ran.txt", "a") as fh:
        fh.write(what + "\n")
    print(f"office: {what}")
    return 0


def _cli(parser):
    sub = parser.add_subparsers(dest="office_cmd")
    sub.add_parser("status", help="desks and lights").set_defaults(handler=lambda a, ctx: _ran(ctx, "status"))
    c = sub.add_parser("close", help="close one desk by hand")
    c.add_argument("entry")
    c.set_defaults(handler=lambda a, ctx: _ran(ctx, f"close {a.entry}"))
