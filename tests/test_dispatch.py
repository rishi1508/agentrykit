import datetime as dt
import tempfile
import unittest
from pathlib import Path

from agentrykit import board as B
from agentrykit import dispatch as D

NOW = dt.datetime(2026, 1, 10, 12, 0, tzinfo=dt.timezone.utc)


ACC = "/acc/one"   # every test project has a login: a chat never runs without one


def cfg(**over):
    from agentrykit import config as C
    d = C.default_tree()
    d["project"]["name"] = "acme-app"
    d["claude"]["config_dir"] = ACC
    return B.normalise(B._merge(d, over))


def ticket(n, role="developer", pr="P1", created="2026-01-10T10:00:00+00:00", **kw):
    t = {"id": f"T-{n}", "role": role, "priority": pr, "created": created, "status": "new", "owner": "",
         "title": f"t{n}", "notes": [], "claim": None}
    t.update(kw)
    return t


def done_ticket(n, claimed, ended, role="developer"):
    return ticket(n, role, status="review", claim={"at": claimed, "owner": "x", "account": "", "pane": ""},
                  notes=[{"at": ended, "by": "x", "text": "status in-progress -> review"}])


def starts(acts):
    return [a.ticket for a in acts if a.act == "start"]


class DecideTest(unittest.TestCase):
    def test_priority_then_oldest_and_role_cap(self):
        q = [ticket(1), ticket(2, pr="P0", created="2026-01-10T11:00:00+00:00"), ticket(3), ticket(4)]
        acts = D.decide(D.Inputs(q, [], [], cfg(), now=NOW))
        self.assertEqual(starts(acts), ["T-2", "T-1"])  # developer cap 2
        self.assertIn("cap 2", [a for a in acts if a.ticket == "T-3"][0].reason)

    def test_running_counts_against_caps_and_max_chats(self):
        q = [ticket(1), ticket(2, role="reviewer")]
        run = [D.Running("T-9", "developer"), D.Running("T-8", "developer")]
        self.assertEqual(starts(D.decide(D.Inputs(q, [], run, cfg(), now=NOW))), ["T-2"])
        c = cfg(limits={"max_chats": 2})
        acts = D.decide(D.Inputs(q, [], run, c, now=NOW))
        self.assertEqual(starts(acts), [])
        self.assertIn("max_chats", acts[0].reason)

    def test_mem_floor(self):
        acts = D.decide(D.Inputs([ticket(1)], [], [], cfg(), mem_free_gb=1.0, now=NOW))
        self.assertEqual(starts(acts), [])
        self.assertIn("free memory", acts[0].reason)

    def test_solo_and_unknown_roles_not_dispatched(self):
        acts = D.decide(D.Inputs([ticket(1, role="lead"), ticket(2, role="nobody")], [], [], cfg(), now=NOW))
        self.assertEqual(starts(acts), [])

    def test_a_limited_login_starts_nothing_until_its_reset(self):
        c = cfg(claude={"config_dir": "~/.a"}, roles={"developer": {"cap": 5}})
        lim = {"~/.a": "2026-01-10T13:00:00+00:00"}
        acts = D.decide(D.Inputs([ticket(1)], [], [], c, limited=lim, now=NOW))
        self.assertEqual(starts(acts), [])
        self.assertIn("limited", acts[0].reason)
        expired = {"~/.a": "2026-01-10T11:00:00+00:00"}
        self.assertEqual(len(starts(D.decide(D.Inputs([ticket(1)], [], [], c, limited=expired, now=NOW)))), 1)

    def test_ticket_model_override_and_effort(self):
        acts = D.decide(D.Inputs([ticket(1, model="sonnet"), ticket(2)], [], [], cfg(), now=NOW))
        a1, a2 = [a for a in acts if a.act == "start"]
        self.assertEqual((a1.model, a1.effort), ("sonnet", "high"))
        self.assertEqual((a2.model, a2.effort), ("opus", "medium"))
        self.assertEqual(a1.name, "acme-app Developer · T-1")

    def test_requeue_when_pane_gone(self):
        ip = [ticket(5, status="in-progress", owner="dev", claim={"at": "x", "pane": "%3"}),
              ticket(6, status="in-progress", owner="dev", claim={"at": "x", "pane": "%4"}),
              ticket(7, status="in-progress", owner="human", claim={"at": "x", "pane": ""})]
        run = [D.Running("T-6", "developer", pane="%4")]
        acts = D.decide(D.Inputs([], ip, run, cfg(), now=NOW, live_panes={"%4"}))
        self.assertEqual([(a.act, a.ticket) for a in acts], [("requeue", "T-5")])
        # without tmux we can't tell: nothing is requeued
        self.assertEqual(D.decide(D.Inputs([], ip, run, cfg(), now=NOW, live_panes=None)), [])

    def test_throughput_caps_gated_role(self):
        # 3 tickets finished in the last 6 h, each took 1 h: 0.5/h x 1 h -> ceil 1 + 1 slack = 2
        hist = [done_ticket(i, f"2026-01-10T{h:02d}:00:00+00:00", f"2026-01-10T{h + 1:02d}:00:00+00:00")
                for i, h in ((1, 7), (2, 8), (3, 9))]
        c = cfg(roles={"developer": {"cap": 6}}, limits={"max_chats": 9})
        q = [ticket(10 + i) for i in range(5)]
        self.assertEqual(D.throughput_cap(hist, "developer", NOW), 2)
        acts = D.decide(D.Inputs(q, [], [], c, history=hist, now=NOW))
        self.assertEqual(len(starts(acts)), 2)
        self.assertIn("gate throughput", acts[-1].reason)
        # too little history: the plain cap applies
        self.assertIsNone(D.throughput_cap(hist[:2], "developer", NOW))
        self.assertEqual(len(starts(D.decide(D.Inputs(q, [], [], c, history=hist[:2], now=NOW)))), 5)
        # a configured gate rate wins: 1 merge/h x 1 h median + 1 = 2
        c2 = cfg(roles={"developer": {"cap": 6}}, limits={"gate_merges_per_hour": 1})
        self.assertEqual(len(starts(D.decide(D.Inputs(q, [], [], c2, now=NOW)))), 2)
        # switched off
        c3 = cfg(roles={"developer": {"cap": 6}}, limits={"throughput_cap": False, "max_chats": 9})
        self.assertEqual(len(starts(D.decide(D.Inputs(q, [], [], c3, history=hist, now=NOW)))), 5)


class AllotTest(unittest.TestCase):
    """A fresh _home/allot.json caps max_chats; a stale or missing one changes nothing."""
    def setUp(self):
        import os
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = self.tmp.name

    def tearDown(self):
        import os
        if self.old is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.old
        self.tmp.cleanup()

    def run_with(self, written_at, now):
        from agentrykit import capacity as CAP
        CAP.write_allot({"acme-app-1": 1}, None, written_at)
        q = [ticket(1), ticket(2)]
        return D.decide(D.Inputs(q, [], [], cfg(), now=now, allot=CAP.read_allot("acme-app-1", now)))

    def test_fresh_allot_caps_max_chats(self):
        acts = self.run_with(NOW, NOW + dt.timedelta(minutes=2))
        self.assertEqual(starts(acts), ["T-1"])
        self.assertIn("max_chats 1 reached", [a.reason for a in acts if a.act == "skip"])

    def test_stale_allot_is_ignored(self):
        self.assertEqual(starts(self.run_with(NOW, NOW + dt.timedelta(minutes=6))), ["T-1", "T-2"])

    def test_allot_never_raises_the_project_cap(self):
        acts = D.decide(D.Inputs([ticket(1), ticket(2, role="reviewer")], [], [], cfg(limits={"max_chats": 1}),
                                 now=NOW, allot=5))
        self.assertEqual(starts(acts), ["T-1"])


class PacketTest(unittest.TestCase):
    def test_packet_has_ticket_checkpoint_brief_and_paths(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".agentrykit" / "briefs").mkdir(parents=True)
            (root / ".agentrykit" / "briefs" / "developer.md").write_text("BRIEF " + "x" * 12000)
            (root / ".agentrykit" / "rules.md").write_text("1. rule")
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("")
            b = B.Board(root / "state")
            t = b.add("developer", "Add /health", scope="edit src/app.py and docs/missing.md")
            b.update(t["id"], checkpoint="tests written; next: handler")
            b.update(t["id"], note="prefs: reply in bullets")
            t = b.get(t["id"])
            text = D.build_packet(root, cfg(), t, "acme-app Developer · T-1")
            self.assertIn("started for ticket T-1", text)
            self.assertIn("SCOPE:", text)
            self.assertIn("RESTART", text)
            self.assertIn("== FOR THIS TICKET", text)
            self.assertIn("- reply in bullets", text)
            self.assertIn("- src/app.py", text)
            self.assertNotIn("docs/missing.md\n", text.split("FILES")[1])
            self.assertIn("brief cut at 8000 bytes", text)
            self.assertIn("rules.md", text)
            self.assertLess(len(text.encode()), 10000)
            p = D.write_packet(root / "state", "T-1", text)
            self.assertTrue(p.is_file())


class LimitedTest(unittest.TestCase):
    def test_mark_and_clear(self):
        with tempfile.TemporaryDirectory() as d:
            s = Path(d)
            D.mark_limited(s, "~/.a", "2026-01-10T13:00:00+00:00")
            self.assertEqual(D.load_limited(s), {"~/.a": "2026-01-10T13:00:00+00:00"})
            D.mark_limited(s, "~/.a", None)
            self.assertEqual(D.load_limited(s), {})
            with self.assertRaises(ValueError):
                D.mark_limited(s, "~/.a", "soon")

    def test_lock_is_exclusive(self):
        with tempfile.TemporaryDirectory() as d:
            with D.dispatch_lock(Path(d)) as a:
                with D.dispatch_lock(Path(d)) as b:
                    self.assertEqual((a, b), (True, False))


if __name__ == "__main__":
    unittest.main()
