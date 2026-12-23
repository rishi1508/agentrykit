"""Fixture plugin: a Deploys panel with two actions and a panel whose render raises."""


def _boom(ctx, w, h):
    raise ValueError("no data")


def _fail(ctx):
    raise RuntimeError("nope")


def register(api):
    api.panel("Deploys", lambda ctx, w, h: [f"deploy {i}" + "x" * 80 for i in range(50)],
              {"A": ("arm", lambda ctx: "armed"), "r": ("run", _fail)})
    api.panel("Broken", _boom)
