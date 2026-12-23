import time

from agentrykit import plugin_api as PA


def register(api):
    api.cap_bonus(lambda view: time.sleep(5) or PA.CapBonus())
