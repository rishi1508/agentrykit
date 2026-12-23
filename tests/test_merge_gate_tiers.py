"""The gate tier comes from the diff. commands.gate_slim runs for a change touching no merge.full_gate_paths
file (nor a protected file or gate input); anything risky runs the full commands.gate; a batch or train decides
on all its tickets' files together. Without gate_slim, every gated merge runs commands.gate as before."""
import tempfile
import unittest
from pathlib import Path

from agentrykit import merge, worktree
from agentrykit._ccommon import load_config, read_events
from c_helpers import TempRepo, sh


class Base(unittest.TestCase):
    gate = 'gate = "echo full >> RAN"'
    slim = 'gate_slim = "echo slim {files} >> RAN"'
    extra = ""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ran = Path(self.tmp.name) / "ran.log"
        cfg = (f'[commands]\n{self.gate}\n{self.slim}\n{self.extra}\n'
               '[worktree]\ndir = "../wt"\n').replace("RAN", str(self.ran))
        self.r = TempRepo(cfg)
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()
        self.tmp.cleanup()

    def wt(self, t, files):
        w = worktree.new(self.root, t, cfg=self.cfg)
        for name, text in files.items():
            (w / name).parent.mkdir(parents=True, exist_ok=True)
            (w / name).write_text(text)
        sh("git add -A && git commit -qm work", w)
        return w

    def runs(self):
        return self.ran.read_text().splitlines() if self.ran.exists() else []

    def tier(self):
        return [e for e in read_events(self.root) if e.get("kind") == "merged"][-1].get("gate_tier")


class GateTiers(Base):

    def test_a_small_change_runs_the_slim_gate_on_its_files(self):
        res = merge.merge_one(self.root, self.wt("T-1", {"app.py": "x\n", "lib/util.py": "y\n"}), cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(self.runs(), ["slim app.py lib/util.py"])
        self.assertEqual(self.tier(), "slim")
        self.assertIn("slim gate", res.message)

    def test_a_risky_path_runs_the_full_gate(self):
        for t, f in (("T-1", "db/migrations/0001.sql"), ("T-2", "src/auth/login.py"), ("T-3", "schema.prisma"),
                     ("T-4", "infra/main.tf")):
            res = merge.merge_one(self.root, self.wt(t, {"app.py": t, f: "x\n"}), cfg=self.cfg)
            self.assertEqual(res.code, merge.OK, res.message)
            self.assertEqual(self.runs()[-1], "full", f)
            self.assertEqual(self.tier(), "full")

    def test_only_deletions_have_no_files_to_name_so_the_full_gate_runs(self):
        merge.merge_one(self.root, self.wt("T-1", {"old.py": "x\n"}), cfg=self.cfg)
        w = worktree.new(self.root, "T-2", cfg=self.cfg)
        sh("git rm -q old.py && git commit -qm rm", w)
        self.assertEqual(merge.merge_one(self.root, w, cfg=self.cfg).code, merge.OK)
        self.assertEqual(self.runs()[-1], "full")

    def test_a_train_decides_on_the_union_of_its_tickets_files(self):
        self.wt("T-1", {"a.py": "a\n"})
        self.wt("T-2", {"b.py": "b\n"})
        res = merge.merge_train(self.root, ["T-1", "T-2"], cfg=self.cfg)
        self.assertEqual(res.merged, ["T-1", "T-2"], res.message)
        self.assertEqual(self.runs(), ["slim a.py b.py"])
        self.assertEqual(self.tier(), "slim")
        self.wt("T-3", {"c.py": "c\n"})
        self.wt("T-4", {"auth/x.py": "x\n"})     # one risky ticket: the whole train runs the full gate
        res = merge.merge_train(self.root, ["T-3", "T-4"], cfg=self.cfg)
        self.assertEqual(res.merged, ["T-3", "T-4"], res.message)
        self.assertEqual(self.runs()[-1], "full")
        self.assertEqual(self.tier(), "full")


class HalvesTakeTheirOwnTier(Base):
    """A train's tier is decided per gated set: a bisect half without the risky ticket runs the slim gate,
    not the full gate the whole train ran (48 min for 63 test files where slim picks 7)."""
    gate = 'gate = "echo full >> RAN; test ! -f bad.flag"'
    slim = 'gate_slim = "echo slim {files} >> RAN; test ! -f bad.flag"'

    def test_a_half_without_the_risky_ticket_runs_slim(self):
        self.wt("T-1", {"bad.flag": "x\n", "a.py": "a\n"})
        self.wt("T-2", {"auth/x.py": "x\n"})
        res = merge.merge_train(self.root, ["T-1", "T-2"], cfg=self.cfg)
        self.assertEqual((res.merged, res.failed), (["T-2"], ["T-1"]), res.message)
        runs = self.runs()
        self.assertEqual(runs[0], "full")                       # the whole train: T-2 is risky
        self.assertIn("slim a.py bad.flag", runs[1:])           # T-1 alone: nothing risky left
        self.assertEqual(runs.count("full"), 2)                 # T-2 alone: still full


class OwnRiskyPaths(Base):
    extra = '[merge]\nfull_gate_paths = ["core/**"]'

    def test_the_project_names_its_own_risky_paths(self):
        merge.merge_one(self.root, self.wt("T-1", {"core/x.py": "x\n"}), cfg=self.cfg)
        merge.merge_one(self.root, self.wt("T-2", {"auth/x.py": "x\n"}), cfg=self.cfg)   # not in this list
        self.assertEqual(self.runs(), ["full", "slim auth/x.py"])


class NamingTests(Base):
    """opt-in, {files} also names the tracked files under merge.slim_test_dirs that contain a changed
    path as a string; a path named by more than merge.slim_test_cap files adds none."""
    extra = '[merge]\nslim_test_dirs = ["tests"]\nslim_test_cap = 2'

    def test_tests_naming_a_changed_path_join_files_and_a_common_path_is_capped(self):
        merge.merge_one(self.root, self.wt("T-1", {
            "tests/test_app.py": "load('app.py')\n", "tests/test_x.py": "load('lib/common.py')\n",
            "tests/test_y.py": "load('lib/common.py')\n", "tests/test_z.py": "load('lib/common.py')\n",
            "docs/app.py.md": "app.py\n"}), cfg=self.cfg)
        res = merge.merge_one(self.root, self.wt("T-2", {"app.py": "x\n", "lib/common.py": "y\n"}), cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(self.runs()[-1], "slim app.py lib/common.py tests/test_app.py")

    def test_a_changed_test_is_not_named_twice(self):
        merge.merge_one(self.root, self.wt("T-1", {"tests/test_app.py": "app.py\n"}), cfg=self.cfg)
        merge.merge_one(self.root, self.wt("T-2", {"app.py": "x\n", "tests/test_app.py": "app.py 2\n"}),
                        cfg=self.cfg)
        self.assertEqual(self.runs()[-1], "slim app.py tests/test_app.py")


class ImportingTests(Base):
    """A test that imports a changed Python module joins {files} too, within merge.slim_test_cap
    (a change to src/pkg/fake.py; a test imports it as pkg.fake, never names the path, and was not run)."""
    extra = '[merge]\nslim_test_dirs = ["tests"]\nslim_test_cap = 2'
    tests = {
        "tests/test_a.py": "from pkg.fake import manifest\n",
        "tests/sub/test_b.py": "import pkg.fake as f\n",
        "tests/test_c.py": "from pkg import (\n    other,\n    fake,\n)\n",
        "tests/test_d.py": "from pkg.fake_two import x\nfrom pkg import fake_two\nimport pkg.faker\n",
        "tests/test_e.py": "from pkg.util import y\n",
        "tests/test_f.py": "from pkg.util import y\n",
        "tests/test_g.py": "from pkg.util import y\n",
        "tests/test_h.py": "import tools.run\n",
    }

    def kept(self, files):
        merge.merge_one(self.root, self.wt("T-1", self.tests), cfg=self.cfg)
        w = self.wt("T-2", {f: "x = 1\n" for f in files})
        return merge.naming_tests(self.cfg, w, files)

    def test_tests_importing_a_changed_src_module_join_and_lookalikes_do_not(self):
        self.cfg["merge"]["slim_test_cap"] = 5
        self.assertEqual(self.kept(["src/pkg/fake.py"]),
                         ["tests/sub/test_b.py", "tests/test_a.py", "tests/test_c.py"])

    def test_a_module_outside_src_and_a_package_init(self):
        self.assertEqual(self.kept(["tools/run.py"]), ["tests/test_h.py"])
        self.assertEqual(merge.naming_tests(self.cfg, self.root, ["src/tools/__init__.py"]), ["tests/test_h.py"])

    def test_a_module_imported_by_more_than_the_cap_adds_none(self):
        self.assertEqual(self.kept(["src/pkg/util.py", "tools/run.py"]), ["tests/test_h.py"])


class SlimTestsCommand(Base):
    """`ak merge --slim-tests BASE` prints, for a gate script that picks its own tests, the test files
    naming or importing what BASE...HEAD changed (merge.slim_test_dirs, or --test-dir; merge.slim_test_cap)."""
    extra = ""

    def test_it_prints_the_tests_importing_what_the_branch_changed(self):
        import contextlib
        import io
        import os
        from agentrykit import cli
        merge.merge_one(self.root, self.wt("T-1", ImportingTests.tests), cfg=self.cfg)
        base = sh("git rev-parse main", self.root)
        w = self.wt("T-2", {"src/pkg/fake.py": "x = 1\n", "tests/test_h.py": "import tools.run  # 2\n"})
        out, cwd = io.StringIO(), os.getcwd()
        try:
            os.chdir(w)
            with contextlib.redirect_stdout(out):
                rc = cli.main(["merge", "--slim-tests", base, "--test-dir", "tests"])
        finally:
            os.chdir(cwd)
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue().split(), ["tests/sub/test_b.py", "tests/test_a.py", "tests/test_c.py"])


class TiersOff(Base):
    slim = ""

    def test_without_gate_slim_every_merge_runs_the_gate(self):
        res = merge.merge_one(self.root, self.wt("T-1", {"app.py": "x\n"}), cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(self.runs(), ["full"])
        self.assertEqual(self.tier(), "full")


if __name__ == "__main__":
    unittest.main()
