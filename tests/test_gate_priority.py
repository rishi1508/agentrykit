"""A slim gate went from ~2 min to 20-25 min: its script ran pytest/tsc at
nice 19 on top of the kit's `limits.gate_nice`, and workers' own builds (tsc -b at nice 0) took the CPU.
While a gate runs, its tick now pushes the build/test processes under kit worker chats to `limits.test_nice`;
claude itself, its shells and every ak process (a queued `ak merge`, its gate) keep their priority."""
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import merge
from agentrykit import slots as S

import os
# the machine gate scheduler sees no load (slots.machine_load): a busy box's loadavg would cap two gates to 1
os.environ.setdefault("AGENTRYKIT_GATE_LOAD", "0")

CLAUDE = {"comm": "claude", "cmd": "claude --agent x", "ticket": "T-1"}


def proc(ppid, comm, cmd="", ticket="T-1", nice=0):
    return {"ppid": ppid, "comm": comm, "cmd": cmd or comm, "ticket": ticket, "nice": nice}


def tree():
    return {
        100: proc(1, "claude", "claude --agent x"),                     # a worker chat
        101: proc(100, "bash", "/bin/bash -c tsc -b"),                  # its Bash tool's shell
        102: proc(101, "node", "node tsc -b"),                          # a build: lowered
        103: proc(102, "node", "node worker"),                          # the build's child: lowered
        110: proc(100, "node", "node mcp-server"),                      # an MCP server, no shell between
        120: proc(100, "bash", "/bin/bash -c ak merge"),
        121: proc(120, "python3", "/usr/bin/python3 -P -m agentrykit merge"),   # a queued or running gate
        122: proc(121, "sh", "/bin/sh -c ./gate.sh"),
        123: proc(122, "python3", "python -m pytest"),                  # the gate's own tests
        200: proc(1, "claude", "claude --agent lead", ticket=""),       # a lead chat: not a worker
        201: proc(200, "bash", "/bin/bash -c npm run build", ticket=""),
        202: proc(201, "node", "node vite build", ticket=""),
        300: proc(1, "claude", "claude --agent y", ticket="T-2"),
        301: proc(300, "zsh", "zsh -c pytest", ticket="T-2"),
        302: proc(301, "python3", "python -m pytest", ticket="T-2", nice=19),   # already lower: left
    }


class WorkerBuildsTest(unittest.TestCase):
    def test_only_builds_and_tests_under_worker_chats_are_picked(self):
        self.assertEqual(sorted(S.worker_builds(tree(), 15)), [102, 103])

    def test_nice_workers_lowers_them_once_and_logs(self):
        done = []
        with mock.patch.object(S, "_procs", return_value=tree()), mock.patch.object(S, "log_event") as ev:
            got = S.nice_workers(Path("/x"), {"limits": {"test_nice": 15}}, renice=lambda pid, n: done.append((pid, n)))
        self.assertEqual(sorted(got), [102, 103])
        self.assertEqual(sorted(done), [(102, 15), (103, 15)])
        ev.assert_called_once()

    def test_off_at_test_nice_0(self):
        with mock.patch.object(S, "_procs", side_effect=AssertionError("no scan when off")):
            self.assertEqual(S.nice_workers(Path("/x"), {"limits": {"test_nice": 0}}, renice=lambda *a: None), [])

    def test_the_real_scan_reads_this_process(self):
        import os
        if not Path("/proc/self/stat").exists():
            self.skipTest("no /proc")
        me = S._procs().get(os.getpid())
        self.assertIsNotNone(me)
        self.assertEqual(me["ppid"], os.getppid())


class GateTickTest(unittest.TestCase):
    def test_the_gate_tick_lowers_worker_builds_even_with_nice_during_gate_off(self):
        seen = {}

        def run_cmd(cmd, cwd, timeout_min, log, *, nice=0, tick=None, tick_sec=20.0, env=None):
            seen.update(nice=nice, tick=tick)
            return 0, ""
        cfg = {"limits": {"gate_nice": 5, "test_nice": 15, "nice_during_gate": 0}}
        with mock.patch.object(merge, "run_cmd", run_cmd), \
                mock.patch.object(S, "machine_gate", return_value=mock.MagicMock()), \
                mock.patch.object(merge.gatescript, "prepared") as prep, \
                mock.patch.object(S, "nice_workers") as nw, mock.patch.object(S, "nice_others") as no:
            prep.return_value.__enter__.return_value = "gate.sh"
            merge.gate_run(cfg, Path("/x"), "gate.sh", Path("/x"), 10, Path("/x/g.log"))
            self.assertEqual(seen["nice"], 5)
            seen["tick"]()
        nw.assert_called_once()
        no.assert_called_once()     # a no-op itself at nice_during_gate 0

    def test_a_gate_that_takes_its_own_turn_holds_no_machine_slot(self):
        for own, asked in ((True, 0), (False, 1)):
            with mock.patch.object(merge, "run_cmd", return_value=(0, "")), mock.patch.object(merge.gatescript, "prepared"), \
                    mock.patch.object(S, "machine_gate", return_value=mock.MagicMock()) as slot:
                rc, _ = merge.gate_run({"commands": {"gate": "gate.sh", "gate_own_turn": own}}, Path("/x"), "gate.sh", Path("/x"), 10, Path("/x/g.log"))
            self.assertEqual((rc, slot.call_count), (0, asked))


if __name__ == "__main__":
    unittest.main()
