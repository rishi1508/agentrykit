"""Temp git repos for C's tests (merge, worktree, slots, watcher)."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

os.environ.setdefault("AGENTRYKIT_TRUST", "all")   # these repos' gate and setup commands are the tests' own


def sh(cmd, cwd):
    return subprocess.run(cmd, cwd=cwd, shell=isinstance(cmd, str), check=True,
                          capture_output=True, text=True).stdout.strip()


class TempRepo:
    """A repo with one commit on main and a config. Sets AGENTRYKIT_STATE for isolation."""

    def __init__(self, config: str = ""):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / "acme-app"
        self.root.mkdir()
        sh("git init -q -b main && git config user.email t@example.invalid && git config user.name t"
           " && git config commit.gpgsign false", self.root)
        (self.root / "app.txt").write_text("v1\n")
        (self.root / ".agentrykit").mkdir()
        self.account = self.base / "acc"   # every chat needs a login
        self.account.mkdir()
        self.write_config(config)
        (self.root / ".gitignore").write_text(".agentrykit/state/\n")
        sh("git add -A && git commit -qm init", self.root)
        self.state = self.root / ".agentrykit" / "state"
        self._env = {k: os.environ.get(k) for k in ("AGENTRYKIT_STATE_DIR", "AGENTRYKIT_STATE", "AGENTRYKIT_ROOT")}
        os.environ["AGENTRYKIT_STATE_DIR"] = str(self.state)
        os.environ.pop("AGENTRYKIT_STATE", None)
        os.environ.pop("AGENTRYKIT_ROOT", None)

    def write_config(self, config: str) -> None:
        """Replace the project config; it keeps the fixture's account unless it names its own."""
        if "[claude]" not in config:
            config += f'\n[claude]\nconfig_dir = "{self.account}"\n'
        (self.root / ".agentrykit" / "config.toml").write_text(config)

    def commit_on(self, wt: Path, name: str, text: str, msg: str = "change") -> None:
        (wt / name).write_text(text)
        sh(f"git add -A && git commit -qm '{msg}'", wt)

    def cleanup(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()
