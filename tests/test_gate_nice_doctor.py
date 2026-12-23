"""Gates took a median 49 min because a project's own gate script reniced itself to 19
(+ ionice -c 3), overriding limits.gate_nice = 0. `ak doctor` and `ak slot status` now warn when a process of a
running gate runs above limits.gate_nice, naming it (the topmost reniced one, not each of its children)."""
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import doctor as D
from agentrykit import slots as S


def proc(ppid, comm, cmd="", nice=0):
    return {"ppid": ppid, "comm": comm, "cmd": cmd or comm, "ticket": "", "nice": nice}


def tree(script_nice=19):
    return {
        500: proc(1, "python3", "python3 -m agentrykit merge T-1"),            # the gate slot holder
        501: proc(500, "sh", "/bin/sh -c ./coord/gate.sh", nice=0),            # run_cmd's child at gate_nice
        502: proc(501, "bash", "bash ./coord/gate.sh", nice=script_nice),      # reniced itself
        503: proc(502, "python3", "python -m pytest", nice=script_nice),       # inherits: not named again
        600: proc(1, "claude", "claude --agent x"),
        601: proc(600, "python3", "python -m pytest", nice=19),                # not under a gate: ignored
    }


CFG = {"limits": {"gate_nice": 0}}


class GateNiceOverTest(unittest.TestCase):
    def over(self, procs, cfg=CFG, holders=({"pid": 500, "slot": 0},)):
        with mock.patch.object(S, "holders", return_value=list(holders)):
            return S.gate_nice_over(Path("/x"), cfg, procs)

    def test_names_the_process_that_reniced_itself(self):
        out = self.over(tree())
        self.assertEqual([(o["pid"], o["nice"], o["limit"]) for o in out], [(502, 19, 0)])
        self.assertIn("pid 502 runs at nice 19, above limits.gate_nice = 0", S.nice_over_line(out[0]))
        self.assertIn("gate.sh", S.nice_over_line(out[0]))

    def test_at_or_below_the_limit_is_fine(self):
        self.assertEqual(self.over(tree(script_nice=0)), [])
        self.assertEqual(self.over(tree(), cfg={"limits": {"gate_nice": 19}}), [])

    def test_no_gate_running_scans_nothing(self):
        with mock.patch.object(S, "_procs", side_effect=AssertionError("no scan without a gate")):
            self.assertEqual(self.over(None, holders=()), [])

    def test_slot_status_line_warns(self):
        st = {"gate": {"slots": 1, "holders": [], "waiting": [], "excludes": [],
                       "nice_over": [{"pid": 502, "nice": 19, "limit": 0, "cmd": "bash ./coord/gate.sh"}]}}
        self.assertTrue(any(ln.startswith("  WARN gate process pid 502") for ln in S.status_lines(st)))


class StatusTabScanTest(unittest.TestCase):
    def test_the_status_tab_never_scans_processes(self):
        """With a gate running, each project's gate lines cost a full /proc scan the tab never showed."""
        from agentrykit import statustab as T
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(S, "holders", return_value=[{"pid": 500, "slot": 0, "held_sec": 60, "label": "T-1"}]), \
                mock.patch.object(S, "_procs", return_value=tree()) as scan:
            self.assertIn("    running: T-1 (1 min)", T.gate_lines(Path(d), CFG))
            scan.assert_not_called()
            self.assertEqual(S.status(Path(d), CFG)["gate"]["nice_over"][0]["pid"], 502)   # others still get it


class ReadEventsKindTest(unittest.TestCase):
    def test_kind_keeps_only_that_kind(self):
        from agentrykit import _ccommon as C
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            C.log_event(root, "a", n=1)
            C.log_event(root, "b", says="a")          # names the kind elsewhere in the line
            C.log_event(root, "a", n=2)
            self.assertEqual([e["n"] for e in C.read_events(root, kind="a")], [1, 2])
            self.assertEqual(len(C.read_events(root)), 3)


class DoctorGateNiceTest(unittest.TestCase):
    def test_doctor_warns_naming_the_process(self):
        d = D.Doctor(Path("/x"), types.SimpleNamespace(raw=CFG))
        with mock.patch.object(S, "holders", return_value=[{"pid": 500}]), \
                mock.patch.object(S, "_procs", return_value=tree()):
            d.check_gate_nice()
        self.assertEqual([(c.status, c.name) for c in d.checks], [("warn", "gate nice")])
        self.assertIn("pid 502", d.checks[0].detail)

    def test_doctor_quiet_when_fine(self):
        d = D.Doctor(Path("/x"), types.SimpleNamespace(raw=CFG))
        with mock.patch.object(S, "holders", return_value=[]):
            d.check_gate_nice()
        self.assertEqual(d.checks, [])


if __name__ == "__main__":
    unittest.main()
