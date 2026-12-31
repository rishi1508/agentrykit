"""A gate that is the project's own merge script: it rebases onto main if main
moved, tests, and fast-forwards main itself. ak merge must count that as merged, not as "main moved"."""
import contextlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import merge, worktree
from agentrykit._ccommon import load_config, read_events
from c_helpers import TempRepo, sh

# The shape of such a script: exit 3 on a rebase conflict, 1 when the tests are red, else land main itself.
STUB = r'''#!/usr/bin/env bash
root=$1 hook=$2
[ -e "$hook/move" ] && { rm "$hook/move"; bash "$hook/mover" "$root"; }
old=$(git rev-parse main)
if ! git merge-base --is-ancestor main HEAD; then
  git rebase main >/dev/null 2>&1 || { git rebase --abort; echo REBASE_CONFLICT; exit 3; }
fi
test ! -e BROKEN || { echo GATE_FAILED; exit 1; }
git update-ref refs/heads/main HEAD "$old" && echo MERGED
'''


class GateLandsTest(unittest.TestCase):
    def setUp(self):
        self.hook = Path(tempfile.mkdtemp(prefix="ak-gatehook-"))
        (self.hook / "gate.sh").write_text(STUB)
        self.r = TempRepo(f'''
[commands]
gate = "bash {self.hook}/gate.sh __ROOT__ {self.hook}"
[worktree]
dir = "../wt"
''')
        self.root = self.r.root
        cfgp = self.root / ".agentrykit" / "config.toml"
        cfgp.write_text(cfgp.read_text().replace("__ROOT__", str(self.root)))
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()
        sh(f"rm -rf {self.hook}", "/")

    def wt(self, t):
        return worktree.new(self.root, t, cfg=self.cfg)

    def main(self):
        return sh("git rev-parse main", self.root)

    def outside_commit(self, name, text):
        """Someone lands on main outside ak while our gate waits (the script's own queue)."""
        (self.hook / "move").write_text("")
        (self.hook / "mover").write_text(
            f'cd "$1" && printf %s {text!r} > {name} && git add {name} && git commit -qm outside\n')

    def test_green_counts_as_merged_and_next_merge_is_not_refused(self):
        w = self.wt("T-1")
        self.r.commit_on(w, "a.txt", "1\n")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(self.main(), sh("git rev-parse HEAD", w))
        w2 = self.wt("T-2")
        self.r.commit_on(w2, "b.txt", "2\n")
        res = merge.merge_one(self.root, w2, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)   # main_problem: the gate's landing was recorded
        log = (self.r.state / "logs" / "merge-results.log").read_text()
        self.assertEqual(log.count(": MERGED "), 2, log)

    def moved(self, gate, before_start=""):
        """A merge whose worktree somebody changes: `before_start` while it waits, or by the gate's own hook."""
        w = self.wt("T-6")
        self.r.commit_on(w, "a.txt", "1\n")
        before = self.main()
        self.cfg["commands"]["gate"] = gate
        real = merge.slots.machine_gate

        @contextlib.contextmanager
        def wait(*a, **k):
            with real(*a, **k) as i:
                sh(before_start or "true", w)
                yield i
        with mock.patch.object(merge.slots, "machine_gate", wait):
            res = merge.merge_one(self.root, w, cfg=self.cfg)
        return res, self.main() != before

    COMMIT = "echo 2 > late.txt && git add late.txt && git commit -qm late"

    def test_a_commit_while_the_gate_waits_lands_nothing(self):
        res, landed = self.moved(f"touch {self.hook}/ran", self.COMMIT)
        self.assertEqual((res.code, landed, (self.hook / "ran").exists()), (merge.CANNOT, False, False), res.message)
        self.assertIn("the branch moved while its gate waited", res.message)

    def test_an_edit_while_the_gate_waits_lands_nothing(self):
        res, landed = self.moved(f"touch {self.hook}/ran", "echo 2 > a.txt")
        self.assertEqual((res.code, landed, (self.hook / "ran").exists()), (merge.CANNOT, False, False), res.message)
        self.assertIn("edited while the gate waited: a.txt", res.message)

    def test_a_commit_while_the_gate_runs_lands_nothing(self):
        res, landed = self.moved(self.COMMIT)
        self.assertEqual((res.code, landed), (merge.CANNOT, False), res.message)
        self.assertIn("the branch moved while its gate ran", res.message)

    def test_a_gate_that_writes_a_tracked_file_still_lands(self):
        res, landed = self.moved("echo 2 > a.txt")
        self.assertEqual((res.code, landed), (merge.OK, True), res.message)

    def test_red_leaves_main(self):
        w = self.wt("T-3")
        before = self.main()
        self.r.commit_on(w, "BROKEN", "x\n")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.RED)
        self.assertEqual(self.main(), before)
        self.assertIn(": RED ", (self.r.state / "logs" / "merge-results.log").read_text())

    def test_gate_rebased_onto_a_newer_main_and_landed_it(self):
        w = self.wt("T-4")
        self.r.commit_on(w, "c.txt", "4\n")
        self.outside_commit("other.txt", "o")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(self.main(), sh("git rev-parse HEAD", w))
        self.assertEqual(sh("git log --format=%s -2 main", self.root).splitlines(), ["change", "outside"])
        self.assertIn(self.main()[:9], res.message)

    def test_outside_landing_that_conflicts_is_red_and_then_owner_only(self):
        """The script meets a main someone moved outside ak and stops on the conflict (exit 3): red, main keeps
        the outside commit, and the owner boundary refuses further merges until `ak merge --accept-main`."""
        w = self.wt("T-5")
        self.r.commit_on(w, "app.txt", "mine\n")
        self.outside_commit("app.txt", "theirs")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.RED, res.message)
        self.assertIn("REBASE_CONFLICT", res.message)
        self.assertEqual(sh("git log --format=%s -1 main", self.root), "outside")
        self.assertIn(": RED ", (self.r.state / "logs" / "merge-results.log").read_text())
        w2 = self.wt("T-7")
        self.r.commit_on(w2, "e.txt", "7\n")
        res = merge.merge_one(self.root, w2, cfg=self.cfg)
        self.assertEqual(res.code, merge.CANNOT)
        self.assertIn("moved outside the gate", res.message)

    def test_train_with_a_landing_gate(self):
        for t, f in (("T-10", "a"), ("T-11", "BROKEN"), ("T-12", "c")):
            self.r.commit_on(self.wt(t), f, "x\n")
        res = merge.merge_train(self.root, ["T-10", "T-11", "T-12"], cfg=self.cfg)
        self.assertEqual(res.code, merge.RED, res.message)
        self.assertEqual(res.failed, ["T-11"])
        self.assertEqual(sorted(res.merged), ["T-10", "T-12"])
        self.assertEqual(sh("git show main:a", self.root), "x")
        self.assertNotEqual(sh("git ls-tree --name-only main", self.root).count("BROKEN"), 1)


if __name__ == "__main__":
    unittest.main()
