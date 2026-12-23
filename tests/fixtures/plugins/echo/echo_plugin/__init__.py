"""Fixture plugin: every hook, all benign."""


def register(api):
    api.cap_bonus(lambda view: None)
    api.duty("tick", 60, lambda ctx: None)
    api.command(lambda parser: parser.add_argument("words", nargs="*"))
    api.config_schema({}, lambda tree: ([], []))
    api.doctor(lambda ctx: [])
