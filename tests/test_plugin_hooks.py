"""Plugin hook points: cap bonus, usage, duties, commands, config, doctor."""
import contextlib
import datetime as dt
import io
import json
import os
import unittest

from agentrykit import board as B
from agentrykit import dispatch as D
from agentrykit import plugin_api as PA
from agentrykit import util
from plugin_helpers import PluginEnv

NOW = dt.datetime(2026, 1, 10, 12, 0, tzinfo=dt.timezone.utc)


def cfg(**over):
    from agentrykit import config as C
    d = C.default_tree()
    d["project"]["name"] = "acme-app"
    d["claude"]["config_dir"] = "/acct/a"
    return B.normalise(B._merge(d, over))


def ticket(n, role="developer"):
    return {"id": f"T-{n}", "role": role, "priority": "P1", "created": "2026-01-10T10:00:00+00:00",
            "status": "new", "owner": "", "title": f"t{n}", "notes": [], "claim": None}


def starts(acts):
    return [(a.ticket, a.account) for a in acts if a.act == "start"]


def alerts(root):
    f = util.state_dir(root) / "events.jsonl"
    if not f.exists():
        return []
    return [e for e in map(json.loads, f.read_text().splitlines()) if e.get("kind") == "watch.alert"]


class Base(unittest.TestCase):
    def setUp(self):
        self.env = PluginEnv()
        self.root = self.env.root

    def tearDown(self):
        self.env.cleanup()

    def inputs(self, queued, c=None, **kw):
        c = c or cfg()
        inp = D.Inputs(queued, [], kw.pop("running", []), c, now=NOW, **kw)
        inp.cap_bonus = PA.clamp_bonus(PA.bonus_hook(self.root, inp), c)
        return inp


class InvarianceTest(Base):
    def test_no_registry_means_no_hooks(self):
        inp = self.inputs([ticket(1)])
        self.assertIsNone(inp.cap_bonus)
        self.assertEqual(PA.doctor_checks(self.root, cfg()), [])
        self.assertEqual(PA.due_duties(self.root, NOW), [])

    def test_escape_hatch_turns_everything_off(self):
        c = cfg(limits={"plugin_cap_bonus_max": 5})
        self.env.install("sample", config="bonus = 5\n")
        self.assertIsNotNone(self.inputs([ticket(1)], c).cap_bonus)
        os.environ["AGENTRYKIT_NO_PLUGINS"] = "1"
        PA.clear_cache()
        self.assertIsNone(self.inputs([ticket(1)], c).cap_bonus)
        self.assertEqual(PA.doctor_checks(self.root, cfg()), [])

    def test_not_enabled_for_this_project(self):
        self.env.install("sample", projects=["other-project-1234abcd"], config="bonus = 5\n")
        self.assertIsNone(self.inputs([ticket(1)], cfg(limits={"plugin_cap_bonus_max": 5})).cap_bonus)

    def test_decide_unchanged_without_plugins(self):
        q = [ticket(1), ticket(2)]
        self.assertEqual(starts(D.decide(D.Inputs(q, [], [], cfg(), now=NOW))),
                         starts(D.decide(self.inputs(q))))


class ContainedTest(Base):
    """A hook that misbehaves: dispatch goes on without it, and says so once an hour."""

    def bonus(self):
        return self.inputs([ticket(1)], cfg(limits={"plugin_cap_bonus_max": 5})).cap_bonus

    def test_exception_is_one_alert(self):
        self.env.install("brittle")
        self.assertIsNone(self.bonus())
        self.assertIsNone(self.bonus())
        self.assertEqual(len(alerts(self.root)), 1)
        self.assertIn("ValueError", str(alerts(self.root)[0]))

    def test_sys_exit_in_a_hook_does_not_end_dispatch(self):
        os.environ["BRITTLE_MODE"] = "bonus_exit"
        self.env.install("brittle")
        self.assertIsNone(self.bonus())
        self.assertIn("SystemExit", str(alerts(self.root)[0]))

    def test_a_wrong_answer_is_no_bonus(self):
        os.environ["BRITTLE_MODE"] = "bonus_text"
        self.env.install("brittle")
        self.assertIsNone(self.bonus())

    def test_timeout(self):
        self.env.install("slow")
        st, _ = PA.call_hook(PA.loaded(self.root).apis["slow"].cap_bonus_fn, None, timeout=0.2)
        self.assertEqual(st, "timeout")

    def test_two_bonuses_mean_neither(self):
        self.env.install("sample", config="bonus = 5\n")
        self.env.install("brittle")
        self.assertIsNone(self.bonus())
        fails = [c for c in PA.doctor_checks(self.root, cfg()) if c.status == "fail"]
        self.assertTrue(any("cap bonus" in c.detail for c in fails), fails)

    def test_alerts_are_hourly(self):
        self.assertTrue(PA.alert_hourly(self.root, "sample", "cap_bonus", "x", now=NOW))
        self.assertFalse(PA.alert_hourly(self.root, "sample", "cap_bonus", "x", now=NOW + dt.timedelta(minutes=30)))
        self.assertTrue(PA.alert_hourly(self.root, "sample", "cap_bonus", "x", now=NOW + dt.timedelta(hours=2)))
        self.assertEqual(len(alerts(self.root)), 2)


class CapBonusTest(Base):
    def test_zero_by_default(self):
        self.env.install("sample", config="bonus = 5\n")
        self.assertIsNone(self.inputs([ticket(1)]).cap_bonus)
        infos = [c for c in PA.doctor_checks(self.root, cfg()) if c.status == "info"]
        self.assertTrue(infos)

    def test_clamped_to_max(self):
        self.env.install("sample", config="bonus = 9\nrole_bonus = 9\n")
        c = cfg(limits={"plugin_cap_bonus_max": 2, "max_chats": 1})
        b = self.inputs([ticket(1)], c).cap_bonus
        self.assertEqual((b.max_chats, b.roles["developer"]), (2, 2))

    def test_bonus_raises_max_chats(self):
        self.env.install("sample", config="bonus = 1\nrole_bonus = 1\n")
        c = cfg(limits={"plugin_cap_bonus_max": 1, "max_chats": 1})
        c["roles"]["developer"]["max"] = 1
        self.assertEqual(len(starts(D.decide(self.inputs([ticket(1), ticket(2), ticket(3)], c)))), 2)

    def test_memory_floor_still_wins(self):
        self.env.install("sample", config="bonus = 4\n")
        c = cfg(limits={"plugin_cap_bonus_max": 4, "mem_floor_gb": 4})
        self.assertEqual(starts(D.decide(self.inputs([ticket(1)], c, mem_free_gb=1.0))), [])

    def test_clamp_never_negative(self):
        b = PA.clamp_bonus(PA.CapBonus(-3, {"x": -1}), {"limits": {"plugin_cap_bonus_max": 3}})
        self.assertEqual((b.max_chats, b.roles["x"]), (0, 0))


class UsageHookTest(Base):
    def test_usage_hook_answers_first(self):
        from agentrykit import capacity as CAP
        self.env.install("meter", config="used = 55.0\n")
        u = CAP.usage(self.root, cfg(capacity={"usage_command": "false"}), NOW)
        self.assertEqual((u.source, u.windows[0].used_pct), ("meter", 55.0))
        self.assertIn("usage", PA.registered(PA.loaded(self.root).apis["meter"]))

    def test_none_falls_through_to_the_chain(self):
        from agentrykit import capacity as CAP
        self.env.install("meter", config="used = -1.0\n")
        self.assertIsNone(PA.usage_hook(self.root, NOW))
        self.assertIsNone(CAP.usage(self.root, cfg(), NOW))

    def test_crash_is_contained_and_alerts(self):
        self.env.install("meter", config="crash = true\n")
        self.assertIsNone(PA.usage_hook(self.root, NOW))
        self.assertTrue(any("meter broke" in str(e) for e in alerts(self.root)))

    def test_undeclared_usage_is_refused(self):
        from agentrykit import plugins as P
        api = P.Api({"name": "x", "hooks": {"cap_bonus": True}})
        with self.assertRaises(P.PluginError):
            api.usage(lambda ctx: None)

    def test_kit_config_has_capacity_keys(self):
        from agentrykit import config as C
        t = C.default_tree()
        self.assertEqual((t["capacity"]["usage_command"], t["capacity"]["window_tokens"]), ("", {}))


class DutyTest(Base):
    def test_due_then_not_due(self):
        self.env.install("sample")
        self.assertEqual(PA.due_duties(self.root, NOW), [("sample", "refresh", 60)])
        PA._record(self.root, "sample", "refresh", last_start=NOW.isoformat())
        self.assertEqual(PA.due_duties(self.root, NOW + dt.timedelta(seconds=30)), [])
        self.assertEqual(len(PA.due_duties(self.root, NOW + dt.timedelta(seconds=61))), 1)

    def test_floor_is_sixty_seconds(self):
        api = PA.Api({"name": "x", "hooks": {"duties": ["d"]}})
        with self.assertRaises(PA.PluginError):
            api.duty("d", 5, lambda c: None)
        with self.assertRaises(PA.PluginError):
            api.duty("undeclared", 60, lambda c: None)

    def test_spawn_runs_in_a_subprocess(self):
        self.env.install("sample")
        rc = PA.spawn_duty(self.root, "sample", "refresh", 60, NOW)
        sd = PA.plugin_state_dir(self.root, "sample")
        self.assertEqual(rc, 0, (sd / "duty-refresh.log").read_text())
        self.assertEqual((sd / "refresh.count").read_text(), "1")
        self.assertIn("refresh ran", (sd / "duty-refresh.log").read_text())

    def test_crashing_duty_is_isolated_and_alerts_on_third(self):
        self.env.install("brittle")
        for i in range(3):
            self.assertEqual(PA.spawn_duty(self.root, "brittle", "boom", 60, NOW + dt.timedelta(minutes=i)), 5)
        self.assertEqual([a["what"] for a in alerts(self.root)], ["duty boom"])
        PA.spawn_duty(self.root, "brittle", "boom", 60, NOW + dt.timedelta(minutes=4))
        self.assertEqual(len(alerts(self.root)), 1)

    def test_hanging_duty_is_killed(self):
        self.env.install("brittle")
        old = PA.DUTY_TIMEOUT_MAX
        PA.DUTY_TIMEOUT_MAX = 2
        try:
            self.assertEqual(PA.spawn_duty(self.root, "brittle", "hang", 60, NOW), 124)
        finally:
            PA.DUTY_TIMEOUT_MAX = old

    def test_lock_prevents_overlap(self):
        self.env.install("sample")
        lock = PA.plugin_state_dir(self.root, "sample") / "duty-refresh.lock"
        with util.file_lock(lock):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(PA.run_duty_here(self.root, "sample", "refresh"), 75)

    def test_unknown_duty(self):
        self.env.install("sample")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(PA.run_duty_here(self.root, "sample", "nope"), 2)

    def test_watch_switch_off(self):
        self.env.install("sample")
        self.assertEqual(PA.run_due(self.root, {"watch": {"plugin_duties": False}}, NOW), [])

    def test_context_cannot_touch_cfg(self):
        self.env.install("sample")
        ctx = PA.context(self.root, "sample", cfg())
        with self.assertRaises(TypeError):
            ctx.cfg["limits"] = {}
        with self.assertRaises(PA.PluginError):
            ctx.run("echo hi", 1)


class WatcherTest(Base):
    def test_alert_event_becomes_a_line_for_the_lead(self):
        from agentrykit import watcher as W
        st = {}
        W.tick(self.root, cfg(), st, tickets=[], slots_st={}, mem_gb=None)
        PA.alert(self.root, "sample", "duty refresh", "failed 3 times")
        items = W.tick(self.root, cfg(), st, tickets=[], slots_st={}, mem_gb=None)
        self.assertTrue(any("plugin sample: duty refresh" in text for _k, text, _u, _to in items), items)


class ConfigTest(Base):
    def test_schema_defaults_and_tables(self):
        self.env.install("sample", config='[[pool]]\ndir = "/pool/a"\nweight = 2\n')
        lp = PA.loaded(self.root)
        c = lp.cfgs["sample"]
        self.assertEqual(c["bonus"], 0)
        self.assertEqual(c["pool"][0]["weight"], 2)

    def test_bad_table_item_is_an_error(self):
        from agentrykit.config import Field
        schema = {"pool": Field("tables", [], "x", item={"weight": Field("int", 1, "w")})}
        errs, _ = PA.validate_config(schema, {"pool": [{"weight": "heavy"}]})
        self.assertTrue(errs)

    def test_unknown_key_is_a_warning(self):
        from agentrykit.config import Field
        errs, warns = PA.validate_config({"a": Field("int", 1, "a")}, {"zzz": 1})
        self.assertEqual(errs, [])
        self.assertTrue(warns)

    def test_invalid_config_turns_plugin_off(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.env.install("sample", config='bonus = 2\nmode = "off"\n')
            lp = PA.loaded(self.root)
        self.assertNotIn("sample", lp.apis)
        self.assertIn("sample", lp.off)
        with contextlib.redirect_stderr(io.StringIO()):
            fails = [c for c in PA.doctor_checks(self.root, cfg()) if c.status == "fail"]
        self.assertTrue(any(c.name == "plugin:sample" for c in fails))

    def test_validate_enabled_reports(self):
        self.env.install("sample", config="bonus = -1\n")
        errs, _ = PA.validate_enabled(self.root)
        self.assertTrue(any("sample" in e for e in errs))

    def test_kit_config_has_new_keys(self):
        from agentrykit import config as C
        t = C.default_tree()
        self.assertEqual(t["limits"]["plugin_cap_bonus_max"], 0)
        self.assertIs(t["watch"]["plugin_duties"], True)


class LoadTest(Base):
    def test_register_crash_is_contained(self):
        os.environ["BRITTLE_MODE"] = "register"
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.env.install("brittle")
            lp = PA.loaded(self.root)
        self.assertIn("brittle", lp.off)
        self.assertIn("brittle", err.getvalue())

    def test_undeclared_hook_is_refused(self):
        os.environ["BRITTLE_MODE"] = "undeclared"
        with contextlib.redirect_stderr(io.StringIO()):
            self.env.install("brittle")
            lp = PA.loaded(self.root)
        self.assertIn("usage", lp.off["brittle"])


class CliDoctorTest(Base):
    def run_ak(self, *argv):
        from agentrykit import cli
        out = io.StringIO()
        cwd = os.getcwd()
        os.chdir(self.root)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                rc = cli.main(list(argv))
        finally:
            os.chdir(cwd)
        return rc, out.getvalue()

    def test_plugin_command(self):
        self.env.install("sample")
        rc, out = self.run_ak("sample", "hello", "acme")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["hello"], "acme")

    def test_doctor_lists_hooks_and_plugin_checks(self):
        self.env.install("sample")
        names = {c.name: c for c in PA.doctor_checks(self.root, cfg())}
        self.assertIn("cap_bonus", names["plugin:sample"].detail)
        self.assertEqual(names["plugin:sample hello"].status, "ok")

    def test_command_cannot_shadow_builtin(self):
        import argparse
        self.env.install("sample")
        p = argparse.ArgumentParser()
        sub = p.add_subparsers()
        sub.add_parser("sample")
        self.assertEqual(PA.add_commands(sub, self.root), [])

    def test_world_readable_config_warns(self):
        self.env.install("sample")
        p = self.env.write_config("sample", "bonus = 0\n")
        os.chmod(p, 0o644)
        self.assertTrue(any(c.status == "warn" and "readable" in c.detail
                            for c in PA.doctor_checks(self.root, cfg())))

    def test_run_duty_via_cli(self):
        self.env.install("sample")
        rc, out = self.run_ak("plugin", "run-duty", "sample", "refresh")
        self.assertEqual(rc, 0)
        self.assertIn("refresh ran", out)


if __name__ == "__main__":
    unittest.main()
