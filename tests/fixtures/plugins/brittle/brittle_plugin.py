"""Fixture: raises in register / cap bonus / duty, steered by BRITTLE_MODE (a comma list)."""
import os
import sys
import time

def MODE():
    return set(filter(None, os.environ.get("BRITTLE_MODE", "").split(",")))


def register(api):
    if "register" in MODE():
        raise RuntimeError("register blew up")
    if "undeclared" in MODE():
        api.usage(lambda ctx: None)
    api.cap_bonus(_bonus)
    api.duty("boom", 60, _boom)
    api.duty("hang", 60, lambda ctx: time.sleep(3600))
    api.command(lambda p: p.set_defaults(handler=lambda a, ctx: 0))


def _bonus(view):
    if "bonus_exit" in MODE():
        sys.exit(3)
    if "bonus_text" in MODE():
        return "five more"
    raise ValueError("bonus blew up")


def _boom(ctx):
    raise SystemExit(5)
