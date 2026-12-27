"""The kit's `ardia` shim retries only Ardia's 'too many programs' refusal, replaying stdin each time."""
import os
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import launch as L

BUSY = ("Ardia didn't let this program control it (Too many programs are connected to Ardia or waiting to be "
        "let in. Try again in a minute.)")


class ArdiaShimTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.shim = self.new_shim(base / "state")
        self.real = base / "real"
        self.real.mkdir()
        self.count = base / "count"

    @staticmethod
    def new_shim(state):
        with mock.patch.object(L, "shim_kit", return_value=Path(__file__).resolve().parent.parent), \
                mock.patch("agentrykit.roles.machine_context", return_value={"ardia": "1", "language": ""}):
            return L.ensure_shim(state)

    def tearDown(self):
        self.tmp.cleanup()

    def fake(self, fails: int, msg: str = BUSY):
        """A fake real ardia: refused `fails` times, then prints its args and stdin."""
        f = self.real / "ardia"
        f.write_text(f"""#!/bin/sh
n=$(cat {self.count} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {self.count}
if [ $n -le {fails} ]; then echo "{msg}" >&2; exit 1; fi
echo "args: $*"; cat
""")
        f.chmod(0o755)

    def run_shim(self, *args, stdin="console.log(1)\n"):
        env = {**os.environ, "PATH": L.with_shim(f"{self.real}{os.pathsep}/usr/bin:/bin", self.shim),
               "AK_ARDIA_RETRY_SLEEP": "0"}
        return subprocess.run([str(self.shim / "ardia"), *args], input=stdin, capture_output=True, text=True,
                              env=env, timeout=60)

    def test_busy_refusal_is_retried_with_stdin_replayed(self):
        self.fake(2)
        r = self.run_shim("browse", "script", "--close")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "args: browse script --close\nconsole.log(1)\n")
        self.assertEqual(r.stderr, "")
        self.assertEqual(self.count.read_text().strip(), "3")

    def test_gives_up_after_four_retries(self):
        self.fake(99)
        r = self.run_shim("browse", "list")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Too many programs", r.stderr)
        self.assertEqual(self.count.read_text().strip(), "5")

    def test_other_errors_pass_through_at_once(self):
        self.fake(1, "outcome_unknown: ECONNRESET")
        r = self.run_shim("browse", "click")
        self.assertEqual((r.returncode, r.stderr), (1, "outcome_unknown: ECONNRESET\n"))
        self.assertEqual(self.count.read_text().strip(), "1")

    def open_pipe(self, *args, first=""):
        """Run the shim with a stdin that never ends; fails instead of hanging."""
        env = {**os.environ, "PATH": L.with_shim(f"{self.real}{os.pathsep}/usr/bin:/bin", self.shim),
               "AK_ARDIA_RETRY_SLEEP": "0"}
        p = subprocess.Popen([str(self.shim / "ardia"), *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, env=env, start_new_session=True)
        try:
            p.stdin.write(first)
            p.stdin.flush()
            code = p.wait(timeout=20)
            return code, p.stdout.read(), p.stderr.read()
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            self.fail("the shim waits for the end of an open stdin")
        finally:
            for f in (p.stdin, p.stdout, p.stderr):
                f.close()

    def test_an_open_stdin_does_not_hang_a_command_that_ignores_it(self):
        """Every ardia command hung when its caller left a pipe open."""
        self.fake(1)
        f = self.real / "ardia"
        f.write_text(f.read_text().replace("; cat\n", "\n"))
        self.assertEqual(self.open_pipe("browse", "tab", "list"), (0, "args: browse tab list\n", ""))
        self.assertEqual(self.count.read_text().strip(), "2")

    def test_a_retry_gets_what_the_refused_try_had_read_already(self):
        self.fake(1)
        f = self.real / "ardia"
        f.write_text(f.read_text().replace("#!/bin/sh\n", "#!/bin/sh\nread line\n").replace("; cat\n", " $line\n"))
        self.assertEqual(self.open_pipe("apply", first="[1]\n"), (0, "args: apply [1]\n", ""))

    def test_nothing_is_put_in_front_in_the_owners_window(self):
        """The tab of `window new` came up in front in the window the owner was using."""
        self.fake(0)
        for args in (("browse", "window", "new", "http://localhost:1/"), ("browse", "--json", "window", "new"),
                     ("browse", "open", "http://localhost:1/", "--show")):
            r = self.run_shim(*args)
            self.assertEqual((r.returncode, r.stdout), (2, ""), args)
            self.assertIn("withTab(", r.stderr)
        self.assertFalse(self.count.exists())      # Ardia itself was never asked
        self.assertEqual(self.run_shim("browse", "window", "--help").returncode, 0)
        with mock.patch.dict(os.environ, {"AK_ARDIA_SHOW": "1"}):
            self.assertEqual(self.run_shim("browse", "window", "new").returncode, 0)

    def test_a_shell_loop_keeps_its_lines(self):
        """`while read url; do ardia browse open $url; done` ended after the first line."""
        self.fake(0)
        env = {**os.environ, "PATH": L.with_shim(f"{self.real}{os.pathsep}/usr/bin:/bin", self.shim)}
        r = subprocess.run(["sh", "-c", "while read u; do ardia browse open $u; done"], input="a\nb\n", text=True,
                           capture_output=True, env=env, timeout=60)
        self.assertEqual(r.stdout, "args: browse open a\nargs: browse open b\n", r.stderr)
        self.assertEqual(self.run_shim("browse", "eval", "--stdin", stdin="1+1").stdout, "args: browse eval --stdin\n1+1")

    def test_a_locale_ardia_accepts(self):
        self.fake(0)
        f = self.real / "ardia"
        f.write_text(f.read_text().replace('echo "args: $*"; cat', 'echo "$LC_ALL"'))
        with mock.patch.dict(os.environ, {"LC_ALL": "", "LC_CTYPE": "", "LANG": "C"}):
            self.assertEqual(self.run_shim("browse", "tab").stdout, "C.UTF-8\n")
        with mock.patch.dict(os.environ, {"LC_ALL": "en_IN.utf8"}):
            self.assertEqual(self.run_shim("browse", "tab").stdout, "en_IN.utf8\n")

    def test_a_large_script_arrives_whole(self):
        self.fake(1)
        big = "x" * 3_000_000
        self.assertEqual(self.run_shim("browse", "script", stdin=big).stdout, "args: browse script\n" + big)

    def test_two_kits_on_path_reach_the_real_ardia(self):
        """Two projects' shims on one PATH called each other in an endless chain."""
        self.fake(0)
        other = self.new_shim(Path(self.tmp.name) / "state2")
        for first, second in ((self.shim, other), (other, self.shim)):
            path = os.pathsep.join(map(str, (first, second, self.real, "/usr/bin", "/bin")))
            p = subprocess.Popen([str(first / "ardia"), "tab", "list"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, env={**os.environ, "PATH": path},
                                 start_new_session=True)
            try:
                out, err = p.communicate("x\n", timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)   # the whole chain, not only its first shim
                p.communicate()
                self.fail("the shims call each other")
            self.assertEqual((p.returncode, out), (0, "args: tab list\nx\n"), err)
        self.assertEqual(self.count.read_text().strip(), "2")


if __name__ == "__main__":
    unittest.main()
