"""Fixture: every hook, benign. Behaviour is steered by its config file (tests write it)."""
import json

from agentrykit import plugin_api as PA
from agentrykit.config import Field


def register(api):
    api.config_schema({
        "mode": Field("str", "", "'off' = ask for no bonus"),
        "bonus": Field("int", 0, "cap bonus asked for", min=0),
        "role_bonus": Field("int", 0, "developer cap bonus asked for", min=0),
        "pool": Field("tables", [], "fake pool", item={"dir": Field("str", "", "dir"), "weight": Field("int", 1, "w")}),
    }, validate=lambda t: ((["bonus and mode=off together make no sense"] if t.get("bonus") and t.get("mode") == "off" else []), []))
    api.cap_bonus(_bonus)
    api.duty("refresh", 60, _refresh)
    api.command(_cli)
    api.doctor(lambda ctx: [PA.Check("ok", "hello", f"state at {ctx.state_dir.name}")])


def _bonus(view):
    import tomllib
    from agentrykit import util
    p = util.plugin_config_path("sample")
    c = tomllib.loads(p.read_text()) if p.exists() else {}
    return PA.CapBonus(max_chats=c.get("bonus", 0), roles={"developer": c.get("role_bonus", 0)}, reason="sample")


def _refresh(ctx):
    n = ctx.state_dir / "refresh.count"
    n.write_text(str(int(n.read_text()) + 1 if n.exists() else 1))
    ctx.log_event("refreshed")
    print("refresh ran")


def _cli(parser):
    sub = parser.add_subparsers(dest="sample_cmd")
    h = sub.add_parser("hello")
    h.add_argument("who", nargs="?", default="world")
    h.set_defaults(handler=lambda a, ctx: print(json.dumps({"hello": a.who, "project": ctx.project_id})) or 0)
