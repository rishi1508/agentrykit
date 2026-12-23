"""agentrykit/logins.py: the kit's own answer (one login), and choosing an add-on."""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentrykit import account as A
from agentrykit import home as H
from agentrykit import logins
from agentrykit import share
from agentrykit import statustab as S

KIT = Path(logins.__file__).resolve().parent.parent


class OneLogin(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dir = str(self.tmp / "a")
        self.cfg = {"claude": {"config_dir": self.dir},
                    "roles": {"assistant": {"kind": "solo"}, "lead": {"kind": "solo"}, "developer": {"kind": "team"}}}
        self.me = logins.OneLogin()

    def usage(self, row, now=1_000_000.0):
        """(the login's row, whether dispatch holds new chats back)"""
        at = dt.datetime.fromtimestamp(now).astimezone()
        with mock.patch.object(S, "read_cache", return_value={self.dir: row}):
            return self.me.usage(self.cfg, now)["rows"], self.me.look(self.tmp, self.cfg, at)

    def test_the_configured_dir_is_the_login_and_nothing_else_runs(self):
        self.assertEqual(self.me.configured({"claude": {"config_dir": self.dir + "/"}}), [self.dir])
        self.assertEqual(self.me.dirs(self.cfg), [self.dir])
        self.assertEqual(self.me.resolve(self.cfg, "", {}), self.dir)
        self.assertEqual(self.me.resolve(self.cfg, self.dir + "/", {}), self.dir)
        with self.assertRaisesRegex(A.NoAccount, "is not the agents' Claude login"):
            self.me.resolve(self.cfg, str(self.tmp / "b"), {})
        for env in ({}, {"CLAUDE_CONFIG_DIR": self.dir}):       # never the one the caller happens to run on
            with self.assertRaisesRegex(A.NoAccount, "no Claude login is chosen"):
                self.me.resolve({}, "", env)
        self.assertEqual(self.me.role_login(self.cfg, "lead"), "")
        self.assertEqual(self.me.cannot_run(self.cfg, {"model": "opus"}), "")
        self.assertEqual(self.me.unusable(self.cfg), set())

    def test_doctor_names_the_missing_login(self):
        self.assertEqual(self.me.doctor_dirs({})[0][0], "fail")
        self.assertIn("claude.config_dir", self.me.doctor_dirs({})[0][3])
        self.assertIn("does not exist", self.me.doctor_dirs(self.cfg)[0][2])
        os.mkdir(self.dir)
        self.assertEqual(self.me.doctor_dirs(self.cfg), [("ok", "claude login", self.dir, "")])

    def test_a_chat_starts_on_the_login_unless_it_is_full_limited_or_resting(self):
        now = dt.datetime.now().astimezone()
        later = (now + dt.timedelta(hours=1)).isoformat()

        def pick(cfg=self.cfg, login=(), limited=None, resting=None):
            inp = SimpleNamespace(cfg=cfg, login=set(login), limited=limited or {}, resting=resting or {})
            return self.me.pick(inp, {"id": "T-1"}, "developer", "opus", "", [], now, [], False)
        self.assertEqual(pick(), (self.dir, "", "opus"))
        for kw, why in (({"cfg": {}}, "no Claude login is chosen"), ({"login": [self.dir]}, "usage ceiling"),
                        ({"limited": {self.dir: later}}, "marked limited until"),
                        ({"resting": {self.dir: later}}, "died at start")):
            got = pick(**kw)
            self.assertIsNone(got[0])
            self.assertIn(why, got[1])

    def test_a_login_never_read_takes_chats(self):
        rows, held = self.usage({})
        self.assertEqual((rows[0]["known"], rows[0]["room"], held), (False, True, set()))

    def test_a_full_five_hours_takes_no_new_chat_until_its_window_resets(self):
        now = 1_000_000.0
        row = {"at": now - 60, "five": 93, "week": 20, "five_reset": now + 3600, "week_reset": now + 86400}
        rows, full = self.usage(row)
        self.assertEqual((rows[0]["five"], rows[0]["week"], rows[0]["age_min"]), (93.0, 20.0, 1))
        self.assertEqual(full, {self.dir})
        rows, full = self.usage({**row, "five_reset": now - 5})
        self.assertEqual((rows[0]["five"], full), (0.0, set()))

    def test_an_old_reading_keeps_no_chat_off(self):
        now = 1_000_000.0
        rows, full = self.usage({"at": now - 2 * 3600, "five": 95, "week": 20, "five_reset": now + 60})
        self.assertTrue(rows[0]["stale"])
        self.assertEqual(full, set())

    # ---- chats kept running
    def look(self, panes, now, start=None):
        started = []
        did = logins.keep_chats(self.tmp, self.cfg, self.tmp, now=now, panes=lambda: panes,
                                start=start or (lambda role, ps: started.append(role)))
        return did, started

    def test_a_role_chat_that_was_running_is_started_again_after_two_looks(self):
        up, gone = {"lead": [{"pane": "%1", "dead": False}]}, {}
        self.assertEqual(self.look(gone, 0), ([], []))           # never seen running: not ours to start
        self.assertEqual(self.look(gone, 60), ([], []))
        self.look(up, 120)
        self.assertEqual(self.look(gone, 180), ([], []))
        did, started = self.look(gone, 240)
        self.assertEqual(started, ["lead"])
        self.assertIn("started again", did[0])

    def test_never_more_than_three_times_an_hour_and_that_is_said_once(self):
        self.look({"lead": [{"pane": "%1", "dead": False}]}, 0)
        dead, said, n = {"lead": [{"pane": "%1", "dead": True}]}, [], 0
        for i in range(1, 12):
            did, started = self.look(dead, i * 60)
            said, n = said + did, n + len(started)
        self.assertEqual(n, 3)
        self.assertEqual(sum("left alone" in x for x in said), 1)

    def test_a_stopped_team_stays_stopped(self):
        self.look({"lead": [{"pane": "%1", "dead": False}]}, 0)
        self.look(None, 60)
        self.assertEqual(self.look({}, 120), ([], []))
        self.assertEqual(self.look({}, 180), ([], []))

    def test_the_top_chat_is_left_to_the_cockpit(self):
        self.assertEqual(logins.solo_roles(self.cfg), {"lead"})

    def home(self, pane, now, session=True, live=None, dry=False):
        got = []
        with mock.patch.object(H, "home_dir", return_value=self.tmp), \
                mock.patch.object(share, "live_chat", return_value=live), \
                mock.patch("agentrykit.account.resolve", return_value="/acc"):
            did = logins.keep_home(now, dry, pane=lambda: pane, session=lambda: session,
                                   start=lambda p, to, msg: got.append(("pane", to)),
                                   new=lambda to, msg: got.append(("new", to)))
        return did, got

    def test_homes_chat_comes_back_in_its_place(self):
        self.assertEqual(self.home({"pane": "%1", "dead": False}, 0), ([], []))
        self.assertEqual(self.home(None, 0, session=False), ([], []))          # ak home down: stays down
        self.assertEqual(self.home(None, 0, live=(1, "/acc")), ([], []))       # open elsewhere: never twice
        self.assertEqual(self.home(None, 0, dry=True)[1], [])
        self.assertEqual(self.home(None, 0)[1], [("new", "/acc")])
        self.assertEqual(self.home({"pane": "%1", "dead": True}, 60)[1], [("pane", "/acc")])
        self.home(None, 120)
        did, got = self.home(None, 180)
        self.assertEqual(got, [])
        self.assertIn("left alone", did[0])


class Choosing(unittest.TestCase):
    """Each case runs `ak`'s code in its own process: the choice is made once per process."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.kit = self.tmp / "kit"
        shutil.copytree(KIT / "agentrykit", self.kit / "agentrykit",
                        ignore=shutil.ignore_patterns("__pycache__", "logins_addon.py", "logins_keys.py"))
        self.addon = self.tmp / "addon"
        (self.addon / "agentrykit").mkdir(parents=True)
        self.addon.chmod(0o700)
        self.profile = self.tmp / "profile.toml"
        self.put("logins_addon", "from agentrykit import logins\nfrom agentrykit import helper_x\n"
                 "class Logins(logins.OneLogin):\n    name = helper_x.NAME\n")
        self.put("helper_x", "NAME = 'mine'\n")
        self.put("logins_keys", "from agentrykit.config import Field\n"
                 "FIELDS = {'extra.x': Field('int', 7, 'an extra')}\nHELP = {'extra': 'More'}\n"
                 "PROFILE = ('extra.x',)\nAFTER = {'extra': 'claude'}\n")

    def put(self, name, text, where=None):
        ((where or self.addon) / "agentrykit" / f"{name}.py").write_text(text)

    def run_py(self, code="", on=True):
        self.profile.write_text(f'[kit]\naddon = "{self.addon}"\n' if on else "")
        env = {"PATH": os.environ["PATH"], "HOME": str(self.tmp), "PYTHONPATH": str(self.kit),
               "XDG_STATE_HOME": str(self.tmp / "st"), "XDG_CONFIG_HOME": str(self.tmp / "cf"),
               "AGENTRYKIT_PROFILE": str(self.profile), "PYTHONDONTWRITEBYTECODE": "1"}
        r = subprocess.run([sys.executable, "-c", "import json\nfrom agentrykit import config as C, logins, cli\n"
                            "who = logins.get()\ncli.build_parser()\n" + code +
                            "\nprint(json.dumps([who.name, logins.folder(), 'extra.x' in C.SCHEMA, logins.problem]))"],
                           cwd=self.tmp, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.splitlines()[-1])

    def test_without_one_the_kit_answers_for_one_login(self):
        self.assertEqual(self.run_py(on=False), ["one login", "", False, ""])

    def test_the_folder_named_in_the_profile_answers(self):
        self.assertEqual(self.run_py(), ["mine", str(self.addon), True, ""])

    def test_a_missing_or_open_folder_is_not_used_and_doctor_says_so(self):
        self.addon.chmod(0o755)
        name, used, _keys, why = self.run_py("assert any(r[0] == 'fail' and 'chmod 700' in r[2] for r in logins.doctor({}))")
        self.assertEqual((name, used), ("one login", ""))
        self.assertIn("not private", why)
        shutil.rmtree(self.addon)
        name, used, _keys, why = self.run_py()
        self.assertEqual((name, used), ("one login", ""))
        self.assertIn("No such file", why)

    def test_one_made_for_an_older_kit_is_not_used(self):
        self.put("logins_keys", "FIELDS, HELP, PROFILE = {}, {}, ()\n")
        name, used, _keys, why = self.run_py()
        self.assertEqual((name, used), ("one login", ""))
        self.assertIn("older kit", why)

    def test_one_that_breaks_leaves_nothing_behind_and_the_kits_own_copy_answers(self):
        self.put("logins_addon", "from agentrykit import logins\nfrom agentrykit import helper_x\n"
                 "class Logins(logins.OneLogin):\n    name = helper_x.NAME\n", self.kit)
        self.put("helper_x", "NAME = 'the way back'\n", self.kit)
        self.put("logins_addon", "from agentrykit import helper_x\n1 / 0\n")
        name, used, _keys, why = self.run_py()
        self.assertEqual((name, used), ("the way back", ""))
        self.assertIn("ZeroDivisionError", why)

    def test_a_running_process_sees_a_change(self):
        code = ("import os, time\nassert not logins.changed()\n"
                f"p = {str(self.addon / 'agentrykit' / 'helper_x.py')!r}\nos.utime(p, (1, 1))\nassert logins.changed()\n")
        self.assertEqual(self.run_py(code)[0], "mine")
        self.assertEqual(self.run_py(f"open({str(self.profile)!r}, 'w').close()\nassert logins.changed()\n")[0], "mine")


if __name__ == "__main__":
    unittest.main()
