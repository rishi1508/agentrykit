"""Hermetic plugin setup for the hook tests: temp XDG dirs, a temp repo, fixture plugins 'installed'
by writing the registry entry the way `ak plugin add` records it (A1 owns the real installer)."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from c_helpers import TempRepo

FIXTURES = Path(__file__).parent / "fixtures" / "plugins"
_XDG = ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "AGENTRYKIT_NO_PLUGINS", "BRITTLE_MODE")


class PluginEnv:
    def __init__(self, config: str = '[project]\nname = "acme-app"\n'):
        self.repo = TempRepo(config)
        self.root = self.repo.root
        self.xdg = tempfile.TemporaryDirectory()
        base = Path(self.xdg.name)
        self._env = {k: os.environ.get(k) for k in _XDG}
        os.environ["XDG_CONFIG_HOME"] = str(base / "config")
        os.environ["XDG_DATA_HOME"] = str(base / "data")
        os.environ.pop("AGENTRYKIT_NO_PLUGINS", None)
        os.environ.pop("BRITTLE_MODE", None)
        self._clear()

    def _clear(self):
        from agentrykit import plugin_api as PA
        PA.clear_cache()
        for m in [m for m in sys.modules if m.endswith("_plugin")]:
            del sys.modules[m]

    def install(self, name: str, *, projects: list[str] | None = None, config: str | None = None,
                **over) -> dict:
        from agentrykit import plugin_api as PA, util
        dest = util.plugins_dir() / name
        shutil.copytree(FIXTURES / name, dest)
        from agentrykit import plugins as P
        try:
            m = P.parse_manifest(dest)
            grant = P._grant(m)
        except P.PluginError:   # a manifest `ak plugin add` refuses: write it as a hand-edited registry would
            import tomllib
            raw = tomllib.loads((dest / P.MANIFEST).read_text())
            m = P.manifest_from_dict({**raw, "guard": {}})
            grant = {**P._grant(m), "guard_allow": raw.get("guard", {}).get("allow", []),
                     "guard_deny": raw.get("guard", {}).get("deny", [])}
        entry = {"name": name, "version": m.version, "api": m.api, "module": m.module, "summary": m.summary,
                 "private": m.private, "source": str(FIXTURES / name), "ref": "", "commit": "",
                 "sha256": P.content_hash(dest), "linked": False, **grant,
                 "projects": projects if projects is not None else [PA.project_id(self.root)], **over}
        reg = PA.registry_path()
        reg.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(reg.read_text()) if reg.exists() else {"version": 1, "plugins": {}}
        data["plugins"][name] = entry
        reg.write_text(json.dumps(data))
        if config is not None:
            self.write_config(name, config)
        self._clear()
        return entry

    def write_config(self, name: str, text: str) -> Path:
        from agentrykit import util
        p = util.plugin_config_path(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        os.chmod(p, 0o600)
        from agentrykit import plugin_api as PA
        PA.clear_cache()
        return p

    def cleanup(self):
        self._clear()
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.xdg.cleanup()
        self.repo.cleanup()
