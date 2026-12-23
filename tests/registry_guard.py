"""The real machine registry, as the person running the suite has it, and the temp-dir rows in it.
Its own module, not conftest: tests import it by name, and tests/boundary has a conftest of its own."""
import os
import tempfile
import tomllib
from pathlib import Path


def _real_registry() -> Path:
    """The machine registry as the person running the suite has it (read before any test changes the env)."""
    if os.environ.get("AGENTRYKIT_REGISTRY"):
        return Path(os.environ["AGENTRYKIT_REGISTRY"])
    if os.environ.get("AGENTRYKIT_PROFILE"):
        return Path(os.environ["AGENTRYKIT_PROFILE"]).parent / "projects.toml"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "agentrykit" / "projects.toml"


def temp_rows(registry: Path) -> set[str]:
    """Keys of the rows in `registry` whose folder is a temp dir: what a test leaves behind."""
    try:
        rows = tomllib.loads(registry.read_text()).get("projects") or {}
    except (OSError, tomllib.TOMLDecodeError):
        return set()
    tmp = Path(tempfile.gettempdir()).resolve()
    return {k for k, r in rows.items() if isinstance(r, dict) and tmp in Path(str(r.get("root", ""))).resolve().parents}


REAL_REGISTRY = _real_registry()
TEMP_ROWS_AT_START = temp_rows(REAL_REGISTRY)
