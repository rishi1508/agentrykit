"""A gate runs a private copy of its script, taken when it starts, so an edit mid-run cannot break it; a gate
script outside the repo is kept in the kit's own git repo (gate-versions), and ak doctor says when it changed."""
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from agentrykit import doctor as D
from agentrykit import config as C
from agentrykit import merge, util
from agentrykit._ccommon import load_config, state_dir
from c_helpers import TempRepo

GOOD = "#!/bin/bash\nsleep 1\nexit 0\n"
BROKEN = "#!/bin/bash\nsleep 1\nfi )\n"   # same first lines: bash reads line 3 only after the sleep


class GateSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.TemporaryDirectory()       # outside the repo, like ~/.local/share/agentrykit/x-gate.sh
        self.data = Path(self.out.name) / "data"
        self._env = {k: os.environ.get(k) for k in ("XDG_DATA_HOME",)}
        os.environ["XDG_DATA_HOME"] = str(self.data)
        self.script = Path(self.out.name) / "proj-gate.sh"
        self.script.write_text(GOOD)
        self.script.chmod(0o755)
        self.r = TempRepo(f'[project]\nname = "acme"\n[commands]\ngate = "{self.script}"\n')
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()
        for k, v in self._env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.out.cleanup()

    def gate(self, cmd=None):
        log = state_dir(self.root) / "logs" / "gate.log"
        return merge.gate_run(self.cfg, self.root, cmd or str(self.script), self.root, 5, log)

    def versions(self) -> Path:
        return self.data / "agentrykit" / "gate-versions"

    def commits(self) -> list[str]:
        r = subprocess.run(["git", "-C", str(self.versions()), "log", "--format=%B%x00", "--", "acme/proj-gate.sh"],
                           capture_output=True, text=True)
        return [c.strip() for c in r.stdout.split("\0") if c.strip()]

    # (a)
    def test_edit_during_the_run_does_not_reach_the_running_gate(self):
        def edit():
            time.sleep(0.4)
            self.script.write_text(BROKEN)
        t = threading.Thread(target=edit)
        t.start()
        rc, tail = self.gate()
        t.join()
        self.assertEqual(rc, 0, tail)
        self.assertEqual(list((state_dir(self.root) / "gate-scripts").glob("*")), [], "the copy is removed after")
        self.assertNotEqual(self.gate()[0], 0, "the next gate runs the edited script")

    def test_env_and_wrappers_and_arguments_are_kept(self):
        self.script.write_text('#!/bin/bash\necho "$FOO $1 $2" > got.txt\n')
        rc, tail = self.gate(f"FOO=x nice -n 5 {self.script} a b")
        self.assertEqual(rc, 0, tail)
        self.assertEqual((self.root / "got.txt").read_text(), "x a b\n")

    def test_the_copy_keeps_the_file_mode(self):
        self.script.write_text('#!/bin/bash\n(stat -c %a "$0" 2>/dev/null || stat -f %Lp "$0") > mode.txt\n')
        self.script.chmod(0o750)
        self.assertEqual(self.gate()[0], 0)
        self.assertEqual((self.root / "mode.txt").read_text().strip(), "750")

    # (b)
    def test_out_of_repo_script_is_versioned_once_per_change(self):
        self.gate()
        got = self.commits()
        self.assertEqual(len(got), 1)
        self.assertIn("acme", got[0])
        self.assertIn(str(self.script), got[0])
        self.assertEqual((self.versions() / "acme" / "proj-gate.sh").read_text(), GOOD)
        self.gate()
        self.assertEqual(len(self.commits()), 1, "unchanged: no new commit")
        self.script.write_text(GOOD.replace("sleep 1", "sleep 0"))
        self.gate()
        self.assertEqual(len(self.commits()), 2)

    def test_a_script_in_the_repo_is_not_versioned(self):
        (self.root / "gate.sh").write_text("#!/bin/bash\nexit 0\n")
        (self.root / "gate.sh").chmod(0o755)
        self.assertEqual(self.gate("./gate.sh")[0], 0)
        self.assertFalse(self.versions().exists())

    def test_ak_trust_versions_it_too(self):
        from agentrykit import gatescript
        gatescript.record(self.root, self.cfg)
        self.assertEqual(len(self.commits()), 1)

    # (c)
    def test_command_without_a_script_runs_as_before(self):
        rc, _ = self.gate("test ! -e BROKEN && echo ran > ran.txt")
        self.assertEqual(rc, 0)
        self.assertEqual((self.root / "ran.txt").read_text(), "ran\n")
        self.assertFalse(self.versions().exists())
        rc, _ = self.gate("test -e BROKEN")
        self.assertEqual(rc, 1)

    def test_a_binary_is_not_copied(self):
        from agentrykit import gatescript
        with gatescript.prepared(self.root, self.cfg, "/bin/true --x", self.root) as cmd:
            self.assertEqual(cmd, "/bin/true --x")
        self.assertFalse(self.versions().exists())

    # (d)
    def doctor_lines(self):
        d = D.Doctor(self.root, C.load(self.root))
        d.check_commands()
        return [c for c in d.checks if c.name == "gate script"]

    def test_doctor_says_when_the_script_changed_since_versioned(self):
        self.gate()
        self.assertEqual(self.doctor_lines(), [])
        self.script.write_text(GOOD + "# edited\n")
        got = self.doctor_lines()
        self.assertEqual(len(got), 1)
        text = got[0].detail + " " + got[0].fix
        self.assertIn(str(self.script), text)
        self.assertIn(f"git -C {self.versions()} log -p acme/proj-gate.sh", text)


if __name__ == "__main__":
    unittest.main()
