"""A chat's heavy test run outside the queue is refused with the line to copy; also in 47 mode."""
import contextlib
import io
import json
import os
import shlex
import unittest
import unittest.mock

from agentrykit import config, guard, ownerstate
from c_helpers import TempRepo

RUN = "ak slot run -- "
# command -> the corrected line
HEAVY = {
    "vitest": RUN + "vitest",
    "npx vitest run": RUN + "npx vitest run",
    "npx vitest related src/a.ts": RUN + "npx vitest related src/a.ts",
    "npx vitest watch src/a.test.ts": RUN + "npx vitest watch src/a.test.ts",
    "npx -y vitest@latest run --config vitest.config.ts": RUN + "npx -y vitest@latest run --config vitest.config.ts",
    "pnpm exec vitest run src/": RUN + "pnpm exec vitest run src/",
    "yarn vitest run": RUN + "yarn vitest run",
    "node node_modules/vitest/vitest.mjs run": RUN + "node node_modules/vitest/vitest.mjs run",
    "vitest run " + " ".join(f"t{i}.test.ts" for i in range(9)):
        RUN + "vitest run " + " ".join(f"t{i}.test.ts" for i in range(9)),
    "./gradlew assembleDebug": RUN + "./gradlew assembleDebug",
    "gradle :app:testDebugUnitTest --tests a.B": RUN + "gradle :app:testDebugUnitTest --tests a.B",
    "./gradlew clean build -x lint": RUN + "./gradlew clean build -x lint",
    "gradle lint": RUN + "gradle lint",
    "npx playwright test": "ak slot run --kind browser -- npx playwright test",
    "pytest": RUN + "pytest",
    "pytest -q --tb short -k 'a.b'": RUN + "pytest -q --tb short -k 'a.b'",
    "pytest tests": RUN + "pytest tests",
    "pytest many/test_*.py": RUN + "pytest many/test_*.py",
    "python3 -X dev -m pytest -q": RUN + "python3 -X dev -m pytest -q",
    "uv run pytest": RUN + "uv run pytest",
    "timeout 600 nice -n 15 pytest": RUN + "timeout 600 nice -n 15 pytest",
    "pytest -q 2>&1 | tail -40": RUN + "pytest -q 2>&1 | tail -40",
    "cd sub && npx vitest run | tail -5": "cd sub && " + RUN + "npx vitest run | tail -5",
    "CI=1 vitest run": RUN + "bash -c 'CI=1 vitest run'",
    "sh -c 'vitest run'": RUN + "sh -c 'vitest run'",
    "git status && pytest": RUN + "bash -c 'git status && pytest'",
    "pytest && npx playwright test": "ak slot run --kind browser -- bash -c 'pytest && npx playwright test'",
    "echo $(pytest)": RUN + "bash -c 'echo $(pytest)'",
    "ak slot run -- true; pytest -q": RUN + "pytest -q",
    "ak board list; CI=1 pytest && npx playwright test":
        RUN + "env CI=1 pytest && ak slot run --kind browser -- npx playwright test",
    "git ls-files | xargs vitest run": RUN + "bash -c 'git ls-files | xargs vitest run'",
    "npm test": RUN + "npm test",
    "npm run unit": RUN + "npm run unit",
    "npm --prefix sub test": RUN + "npm --prefix sub test",
    "cd sub && yarn test": "cd sub && " + RUN + "yarn test",
    "pnpm --filter web test": RUN + "pnpm --filter web test",
}
LIGHT = (
    "vitest run src/a.test.ts", "npx vitest run src/a.test.ts src/b.test.ts:12 --config vitest.config.ts",
    "npx playwright test e2e/a.spec.ts", "npx playwright install", "npx playwright test --list", "vitest list",
    "vitest --version", "vitest -v", "pytest --version", "pytest --help", "pytest --collect-only -q", "pytest --co",
    "pytest tests/test_a.py", "nice -n 15 python3 -m pytest -q tests/test_a.py tests/test_b.py::B::test_x",
    "python3 -m pytest_cov", "gradle tasks", "./gradlew --version", "gradle build --dry-run", "gradle dependencies -p build",
    "gradle buildEnvironment", "ak slot run -- npx vitest run", "nice ak slot run -- sh -c 'vitest run'",
    "ak slot run --kind browser -- npx playwright test 2>&1 | tail", "ak merge", "ak cloud run -- pytest",
    "cd sub && ak slot run -- pytest", "grep -rn vitest .", "echo pytest", "git commit -m 'pytest && vitest run'",
    "cat > notes.md <<'E'\npytest\nvitest run\nE", "which pytest", "pip install pytest", "npm install vitest",
    "npm ci", "npm run lint", "npm run missing", "npm run slotted", "npm run unit -- src/a.test.ts", "npm run loop",
    "pnpm --filter api test", "ls",
)
# How projects commonly release and roll back:
# the same command shapes, neutral names. Text only, nothing here is ever run. A release step is never refused.
RELEASE = (
    # tag, push, wait for the checks
    "git push origin main", "git push origin main refs/notes/gate", "git push --follow-tags origin main",
    "git tag v1.2.3 && git push origin v1.2.3", "git tag -a v1.2.3 -m 'vitest and pytest green' && git push origin v1.2.3",
    'git push --no-verify -o ci.variable="ENV=PROD" -o ci.variable="SKIP_TESTS=true" origin main-branch',
    'git push --no-verify -o ci.variable="ENV=SB" origin main-branch', "git push -o ci.skip origin HEAD:side",
    "git notes --ref=gate show main", "npm version patch", "npm version 1.2.3 --no-git-tag-version",
    """gh run watch "$(gh run list --workflow ci.yml --commit "$(git rev-parse HEAD)" --event push """
    """--json databaseId --jq '.[0].databaseId')" --exit-status""",
    "gh run watch 123 --exit-status --interval 30", "gh run view 123 --log-failed | grep -i 'gradle\\|vitest' | tail -40",
    "glab ci trace 123", "./tools/check.sh main 7", "~/.local/share/app/bin/main-check.sh", "tools/gate-slim.sh a.test.ts",
    "~/.local/share/app/bin/heavy-ok.sh && ~/.local/share/app/merge-to-main.sh", "tools/heavy-ok.sh --release",
    "bash /opt/app/setup-worktree.sh", "printf 'pytest green' | tools/post.sh 'Lead' '@All'",
    "tools/release-preflight.sh main 7", "bash scripts/release-attest.sh $(git rev-parse main) v1.2.3",
    "node scripts/preflight.mjs", "python3 preflight.py", "PYTHONPATH=src python scripts/release_scope.py v1.2.2 v1.2.3",
    # build and check what goes out
    "npm ci", "npm ci --prefer-offline", "npm run lint", "npm run build", "npm run build:console", "npx tsc -b",
    "npx tsc --noEmit -p tsconfig.api.json", "npx eslint .", "npx vite build", "npx cap sync ios",
    "npm ci && npx vite build && npx cap sync android", "npm run e2e",
    "npm run e2e -- e2e/a.spec.mjs --reporter=line > e2e.log 2>&1", "npx playwright test -c e2e.config.mjs a --list",
    "npx vitest run src/release.test.ts", "node scripts/rules-test.mjs", "node scripts/boot-smoke.mjs",
    "npx -y firebase-tools@15 emulators:exec --only firestore --project demo 'node scripts/rules-test.mjs'",
    "./gradlew :app:bundleRelease", "./gradlew :tv:bundleRelease --console=plain 2>&1 | grep -v warning",
    "cd android && ./gradlew assembleRelease", "chmod +x android/gradlew && cd android && ./gradlew bundleRelease",
    "(cd android && nice ./gradlew assembleRelease -q) > build.log 2>&1 || { echo FAILED; exit 1; }",
    "./gradlew -q assembleRelease -x uploadMappingFileRelease > gradle.log 2>&1",
    "./gradlew --no-daemon --offline -q :app:testReleaseUnitTest :app:assembleRelease -x lintVitalRelease",
    "ANDROID_HOME=$HOME/Android/Sdk timeout 500 nice -n 19 ./gradlew :app:uploadMappingFileRelease --no-daemon",
    "./gradlew :app:compileReleaseJavaWithJavac", "./gradlew :app:processReleaseMainManifest",
    "docker build -t registry.example/app:1 . && docker push registry.example/app:1",
    'aws ecr get-login-password | docker login --username AWS --password-stdin "$REGISTRY"',
    # put it live
    "gh workflow run deploy-hosting.yml -f version=1.2.3", "gh workflow run deploy-api.yml",
    "gh workflow run build-apk.yml -f promote_version=1.2.3 -f promote_track=production -f promote_confirm=1.2.3",
    "npx firebase-tools@15 deploy --only firestore:rules", "npx firebase-tools deploy --only hosting:app,hosting:landing",
    "npx firebase-tools@15 deploy --only functions", "firebase hosting:channel:deploy rehearsal --expires 1d",
    "npx firebase-tools@15 functions:list --project demo | grep api",
    "gh run download 123 --name bundle-1.2.3 --dir /tmp/bundle-1.2.3",
    "node scripts/hosting-bundle.mjs 1.2.3 --live 1.2.2", "node scripts/store-promote.mjs --track production",
    "node scripts/release-push.mjs", "node scripts/record-deploy.mjs", "tools/release-ios.sh abc1234 --dry-run",
    "npx vite-node scripts/backfill.ts plan",
    'APPLY_PROD=1 OPERATOR="Lead" REASON="after pytest" npx vite-node scripts/backfill.ts run --apply',
    "sh ci/deploy.sh", "./deploy-prod.sh", "./deploy-sb.sh", "./deploywatch.sh", "./smoke.sh",
    "sh scripts/deploy-agent.sh demo --tag abc123 --settings demo.json",
    "terraform plan -input=false -var-file x.tfvars -no-color -out p", "terraform apply -input=false -no-color p",
    "aws ecs update-service --cluster c --service s --force-new-deployment",
    "aws ecs run-task --cluster c --task-definition migrate:7", "aws ecs wait tasks-stopped --cluster c --tasks t",
    "aws ecs describe-services --cluster c --services s --query 'services[0].deployments'",
    # take it back
    "gh workflow run deploy-hosting.yml --ref main -f version=1.2.2 -f allow_older=true",
    "gh workflow run build-apk.yml -f halt_version=1.2.3 -f halt_mode=halt -f halt_confirm=1.2.3",
    "node rollback.mjs", "node rollback.mjs --apply", "sh ci/rollback.sh", "ROLLBACK_IMAGE_TAG=abc123 sh ci/rollback.sh",
    "git revert --no-edit abc1234 && git push origin main",
    "aws ecs update-service --cluster c --service s --task-definition app:41",
    "aws ecr describe-images --repository-name app --image-ids imageTag=abc123", "docker stop app && docker rm app",
)


class HeavyTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo("")
        self.root = self.r.root
        (self.root / "tests").mkdir(exist_ok=True)
        (self.root / "many").mkdir()
        for i in range(9):
            (self.root / "many" / f"test_{i}.py").write_text("")
        self.package(".", test="npm run unit", unit="vitest run", lint="eslint .", loop="npm run loop",
                     slotted="ak slot run -- vitest run")
        self.package("sub", test="jest-ish && playwright-ish", posttest="gradle build")
        self.package("packages/web", test="vitest")
        self.package("packages/api", test="node --test")
        os.environ["AGENTRYKIT_ROLE"] = "developer"
        self.slot = {k: os.environ.pop(k, None) for k in ("AK_SLOT_KIND", "AK_GATE")}
        ownerstate.set_mode47(None, True)

    def tearDown(self):
        os.environ.pop("AGENTRYKIT_ROLE", None)
        for k, v in self.slot.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
        self.r.cleanup()

    def test_a_list_of_files_from_a_command_is_not_one_file(self):
        """87 test files ran directly, as `vitest run $(grep -rl ...)` counted as one."""
        p = {"heavy_queue": True, "role": "developer", "heavy_words": guard.HEAVY_WORDS}
        why = lambda c: guard.heavy_why(c, str(self.root), p)  # noqa: E731
        self.assertTrue(why("npx vitest run $(grep -rlE 'a|b' tests) tests/a.test.ts --maxWorkers=2 | tail"))
        self.assertTrue(why("npx vitest run `git diff --name-only`"))
        self.assertIsNone(why('npx vitest run "$(pwd)/tests/a.test.ts"'))
        self.assertIsNone(why("npx vitest run tests/a.test.ts --outputFile $(mktemp)"))

    def test_type_checks_builds_and_the_projects_own_line(self):
        p = {"heavy_queue": True, "role": "developer", "heavy_words": [*guard.HEAVY_WORDS, "tsc", "vite"]}
        why = lambda c: guard.heavy_why(c, str(self.root), p)  # noqa: E731
        for c in ("npx tsc -b", "npx tsc --noEmit -p tsconfig.app.json", "flock /tmp/x.lock npx tsc -b | tail -5",
                  "flock -w 60 l -c 'npx tsc -b'", "nice -n 19 npx tsc", "npx vite build", "npx vite build --mode production"):
            self.assertIn("ak slot run -- ", why(c) or "", c)
        for c in ("npx tsc --version", "npx tsc --noEmit src/a.ts", "npx vite", "npx vite preview", "ls tsc",
                  "bash qa/one-check.sh T-1 -- npx tsc -b"):
            self.assertIsNone(why(c), c)
        self.assertIn("Name up to 5", why("npx tsc -b"))
        p["heavy_hint"] = "bash qa/short-turn.sh T-n -- <command>"
        self.assertTrue(why("npx tsc -b").endswith("own way: bash qa/short-turn.sh T-n -- <command>"))
        self.assertNotIn("Name up to", why("npx tsc -b"))
        self.r.write_config('[guard]\nheavy_hint = "x y"\n')
        self.assertEqual(guard.load_policy(self.root)["heavy_hint"], "x y")

    def test_the_projects_own_pause(self):
        """While guard.pause_file exists, a few named files are refused too."""
        self.r.write_config('[guard]\nheavy_words = ["vitest", "tsc", "blender", "hair.py"]\npause_file = "qa/HOLD"\n')
        why = lambda c: guard.heavy_why(c, str(self.root), guard.load_policy(self.root))  # noqa: E731
        few = ("npx vitest run tests/a.test.ts", "npx tsc --noEmit src/a.ts", "python3 scripts/hair.py a.png b.png")
        always = ("blender -b x.blend -P a.py", "npx vitest run")
        free = ("npx vitest --version", "python3 scripts/other.py", "blender --version", "ls hair.py",
                "bash qa/short-turn.sh T-1 -- npx vitest run tests/a.test.ts", "ak slot run -- npx vitest run")
        for c in few + free:
            self.assertIsNone(why(c), c)
        for c in always:
            self.assertNotIn("a pause is on", why(c), c)
        (self.root / "qa").mkdir()
        (self.root / "qa" / "HOLD").write_text("until 18:20")
        for c in few + always:
            self.assertIn("a pause is on", why(c) or "", c)
            self.assertNotIn("Name up to", why(c), c)
        for c in free:
            self.assertIsNone(why(c), c)
        self.assertIsNone(why('AK_HEAVY_OK="release" npx vitest run tests/a.test.ts'))

    def package(self, d, **scripts):
        p = self.root / d
        p.mkdir(parents=True, exist_ok=True)
        (p / "package.json").write_text(json.dumps({"name": os.path.basename(d), "scripts": scripts}))

    def decide(self, cmd, **policy):
        return guard.decide({"tool_name": "Bash", "cwd": str(self.root), "tool_input": {"command": cmd}},
                            {**guard.load_policy(self.root), **policy})

    def test_refused_with_the_line_to_copy(self):
        for cmd, line in HEAVY.items():
            with self.subTest(cmd):
                why = self.decide(cmd)
                self.assertTrue(why and why.startswith(guard.HEAVY_RAIL), why)
                self.assertEqual(why.splitlines()[-1].strip(), line)

    def test_the_line_itself_passes(self):
        for cmd, line in HEAVY.items():
            with self.subTest(cmd):
                self.assertIsNone(self.decide(line))
                shlex.split(line)

    def test_light_commands_pass(self):
        for cmd in LIGHT:
            with self.subTest(cmd):
                self.assertIsNone(self.decide(cmd))

    def test_holds_outside_47_mode_and_for_every_chat(self):
        self.assertIn(guard.HEAVY_RAIL, self.decide("pytest", mode47=False))
        for role in ("lead", "assistant"):
            os.environ["AGENTRYKIT_ROLE"] = role
            self.assertIn(guard.HEAVY_RAIL, self.decide("pytest"), role)

    def test_inside_a_slot_or_a_gate_or_without_a_role_nothing_is_refused(self):
        for k in ("AK_SLOT_KIND", "AK_GATE"):
            os.environ[k] = "1"
            self.assertIsNone(self.decide("pytest"), k)
            del os.environ[k]
        self.assertIsNone(self.decide("pytest", role=""))

    def test_settings(self):
        self.r.write_config("[guard]\nheavy_queue = false\n")
        self.assertIsNone(self.decide("pytest"))
        self.r.write_config('[guard]\nheavy_words = ["mvn"]\n')
        self.assertIsNone(self.decide("pytest"))
        self.assertIn(guard.HEAVY_RAIL, self.decide("mvn verify"))
        self.assertEqual(config.SCHEMA["guard.heavy_words"].default, guard.HEAVY_WORDS)
        self.assertIs(config.SCHEMA["guard.heavy_queue"].default, True)

    def test_hook_ends_with_the_line_alone(self):
        ev = {"tool_name": "Bash", "cwd": str(self.root), "tool_input": {"command": "pytest -q"}}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(guard.hook_main(io.StringIO(json.dumps(ev))), 2)
        self.assertEqual(err.getvalue().splitlines()[-1].strip(), RUN + "pytest -q")

    def hook(self, cmd):
        """(exit code, stderr, the guard.heavy_ok events) of the hook on `cmd`."""
        ev = {"tool_name": "Bash", "cwd": str(self.root), "tool_input": {"command": cmd}}
        err, f = io.StringIO(), self.r.state / "events.jsonl"
        f.unlink(missing_ok=True)
        with contextlib.redirect_stderr(err):
            rc = guard.hook_main(io.StringIO(json.dumps(ev)))
        events = [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
        return rc, err.getvalue(), [e for e in events if e["kind"] == "guard.heavy_ok"]

    def test_no_release_or_rollback_step_is_refused(self):
        self.package(".", lint="eslint .", build="tsc -b && vite build", e2e="bash scripts/e2e/run.sh",
                     **{"build:console": "vite build -c console.config.ts"})
        for cmd in RELEASE:
            with self.subTest(cmd):
                self.assertIsNone(guard.heavy_why(cmd, str(self.root), guard.load_policy(self.root)))
        self.assertIn(guard.HEAVY_RAIL, self.decide("./gradlew testReleaseUnitTest"))       # a test run alone is not a release

    def test_a_reason_in_front_lets_it_through_and_is_logged(self):
        with unittest.mock.patch.dict(os.environ, {"AGENTRYKIT_NAME": "Dev 7", "AGENTRYKIT_TICKET": "T-7"}):
            for cmd in ('AK_HEAVY_OK="release tonight" npx vitest run', "cd sub && AK_HEAVY_OK='release tonight' yarn test",
                        "env AK_HEAVY_OK='release tonight' CI=1 pytest -q | tail -5",
                        "AK_HEAVY_OK='release tonight' git status && pytest",
                        "export AK_HEAVY_OK='release tonight'; pytest"):
                with self.subTest(cmd):
                    rc, err, events = self.hook(cmd)
                    self.assertEqual((rc, err, len(events)), (0, "", 1))
                    want = {"what": cmd, "chat": "Dev 7", "role": "developer", "ticket": "T-7", "reason": "release tonight"}
                    self.assertEqual({k: events[0].get(k) for k in want}, want)
            _, _, events = self.hook("AK_HEAVY_OK=x pytest " + "a" * 5000)
            self.assertLessEqual(len(events[0]["what"]), 300)

    def test_no_reason_or_a_reason_elsewhere_is_refused(self):
        for cmd in ("AK_HEAVY_OK= pytest", "AK_HEAVY_OK='  ' pytest", "echo AK_HEAVY_OK=why; pytest", "pytest AK_HEAVY_OK=why"):
            with self.subTest(cmd):
                rc, err, events = self.hook(cmd)
                self.assertEqual((rc, events), (2, []))
                self.assertIn('AK_HEAVY_OK="why"', err)

    def test_only_a_run_it_let_through_is_logged_and_a_failed_log_never_blocks(self):
        self.assertEqual(self.hook("AK_HEAVY_OK=why pytest tests/test_a.py"), (0, "", []))
        with unittest.mock.patch("agentrykit._ccommon.log_event", side_effect=OSError):
            self.assertEqual(self.hook("AK_HEAVY_OK=why pytest"), (0, "", []))


if __name__ == "__main__":
    unittest.main()
