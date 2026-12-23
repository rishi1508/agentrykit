"""AgentryKit: run a small team of Claude Code agents on one repository."""
__version__ = "0.2.0"
# Nothing runs on import: the umask is tightened by the commands themselves (util.tighten_umask, called from
# cli.main and the machine ticker), so a program that merely imports the package keeps its own umask.
