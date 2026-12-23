"""Fixture: answers the usage hook. Its config steers it: used = -1 -> None, crash = true -> raises."""
from agentrykit import plugin_api as PA
from agentrykit.config import Field


def register(api):
    api.config_schema({"used": Field("float", 40.0, "used pct to report"),
                       "crash": Field("bool", False, "raise instead")})
    api.usage(_usage)


def _usage(ctx):
    if ctx.plugin_cfg.get("crash"):
        raise RuntimeError("meter broke")
    if ctx.plugin_cfg.get("used", 40.0) < 0:
        return None
    return PA.Usage((PA.Window("5h", float(ctx.plugin_cfg.get("used", 40.0)), ctx.now.isoformat(), 0.0),), "meter")
