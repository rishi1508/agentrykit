import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import util


class UtilTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_atomic_write_and_mode_kept(self):
        p = self.d / "a" / "f.txt"
        util.atomic_write(p, "one")
        os.chmod(p, 0o600)
        util.atomic_write(p, b"two")
        self.assertEqual(p.read_text(), "two")
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        self.assertEqual([x.name for x in p.parent.iterdir()], ["f.txt"])   # no temp left

    def test_file_lock_excludes_and_times_out(self):
        lk = self.d / "l.lock"
        with util.file_lock(lk):
            with self.assertRaises(util.LockTimeout):
                with util.file_lock(lk, timeout=0.1):
                    pass
        with util.file_lock(lk, timeout=0):
            pass

    def test_file_lock_waits(self):
        lk = self.d / "w.lock"
        got = []

        def holder():
            with util.file_lock(lk):
                time.sleep(0.2)
        t = threading.Thread(target=holder)
        t.start()
        time.sleep(0.05)
        with util.file_lock(lk, timeout=5):
            got.append(1)
        t.join()
        self.assertEqual(got, [1])

    def test_run(self):
        self.assertEqual(util.run(["true"]).returncode, 0)
        self.assertEqual(util.run("echo hi").stdout.strip(), "hi")
        self.assertEqual(util.run(["no-such-binary-xyz"]).returncode, 127)
        self.assertEqual(util.run(["sleep", "2"], timeout=0.2).returncode, 124)
        self.assertEqual(util.run("echo $AK_T", env={"AK_T": "v"}).stdout.strip(), "v")

    def test_project_root_and_state_dir(self):
        repo = self.d / "Acme App"
        (repo / "sub").mkdir(parents=True)
        util.run(["git", "init", "-q", str(repo)], check=True)
        self.assertEqual(util.find_project_root(repo / "sub"), repo.resolve())
        (repo / ".agentrykit").mkdir()
        (repo / ".agentrykit" / "config.toml").write_text("")
        self.assertEqual(util.find_project_root(repo / "sub"), repo.resolve())
        pid = util.project_id(repo, "Acme App")
        self.assertRegex(pid, r"^acme-app-[0-9a-f]{8}$")
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.d / "st")}, clear=False):
            os.environ.pop("AGENTRYKIT_STATE_DIR", None)
            sd = util.state_dir(repo, "Acme App")
            self.assertEqual(sd, self.d / "st" / "agentrykit" / pid)
            self.assertTrue(sd.is_dir())
        with mock.patch.dict(os.environ, {"AGENTRYKIT_STATE_DIR": str(self.d / "ov")}):
            self.assertEqual(util.state_dir(repo), self.d / "ov")

    def test_worktree_shares_project_id(self):
        repo = self.d / "r"
        util.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        util.run(["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=a",
                  "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        wt = self.d / "wt"
        util.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt)], check=True)
        self.assertEqual(util.project_id(repo, "r"), util.project_id(wt, "r"))
        self.assertEqual(util.project_id(repo), util.project_id(wt))
        self.assertEqual(util.project_root(wt), repo.resolve())
        self.assertEqual(util.project_root(wt / "sub" if (wt / "sub").exists() else wt), repo.resolve())
        with mock.patch.dict(os.environ, {"AGENTRYKIT_ROOT": str(self.d / "else")}):
            self.assertEqual(util.project_root(wt), (self.d / "else").resolve())
        plain = self.d / "plain" / "deep"
        (self.d / "plain" / ".agentrykit").mkdir(parents=True)
        plain.mkdir()
        self.assertEqual(util.project_root(plain), (self.d / "plain").resolve())

    def test_estimate_tokens(self):
        self.assertEqual(util.estimate_tokens(""), 0)
        self.assertEqual(util.estimate_tokens("abcd" * 100), 100)


if __name__ == "__main__":
    unittest.main()
