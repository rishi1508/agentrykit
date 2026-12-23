"""`akd` contract tests (peer checks, requests, refusals).

Peer credentials and the process table are faked: these run as one uid in the normal suite. The real
two-uid attacks belong to the boundary harness."""
from __future__ import annotations

import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import akd

OWNER, AGENT, GATE, STRANGER = 1000, 2001, 2002, 3000


class FakeProcs:
    """pid -> (ppid, start time); what /proc (or ps) would say."""

    def __init__(self, table: dict[int, tuple[int, str]]):
        self.table = dict(table)

    def info(self, pid: int):
        return self.table.get(pid)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = akd.LaunchStore(Path(self.tmp.name) / "launches")
        # 1 init; 50 the cockpit's sudo; 100 the entry, exec'd into claude; 200 claude's bash; 300 a tool
        self.procs = FakeProcs({1: (0, "1"), 50: (1, "40"), 100: (50, "41"), 200: (100, "42"),
                                300: (200, "43"), 900: (1, "90")})
        self.broker = akd.Broker(store=self.store, owner_uid=OWNER, agent_uid=AGENT, gate_uid=GATE,
                                 proc_info=self.procs.info)

    def launch(self, role="developer", ticket="T-7", bind_pid=100):
        rec = self.store.create(role=role, ticket=ticket, worktree="/clones/T-7", number="1", project="p")
        if bind_pid is not None:
            r = self.ask(akd.Peer(pid=bind_pid, uid=AGENT), {"v": 1, "op": "launch.get", "id": rec["id"]})
            self.assertTrue(r["ok"], r)
        return rec

    def ask(self, peer: akd.Peer, req) -> dict:
        line = req if isinstance(req, (bytes, str)) else json.dumps(req)
        if isinstance(line, str):
            line = line.encode()
        return json.loads(self.broker.handle_line(peer, line))


class WhoAmITest(Base):
    def test_the_owner_is_known_by_uid(self):
        r = self.ask(akd.Peer(pid=900, uid=OWNER), {"v": 1, "op": "whoami"})
        self.assertEqual((r["ok"], r["kind"], r["uid"]), (True, "owner", OWNER))

    def test_role_and_ticket_come_from_the_launch_not_the_request(self):
        self.launch(role="developer", ticket="T-7")
        r = self.ask(akd.Peer(pid=300, uid=AGENT),
                     {"v": 1, "op": "whoami", "role": "lead", "ticket": "T-1", "by": "the owner"})
        self.assertEqual((r["kind"], r["role"], r["ticket"]), ("agent", "developer", "T-7"))
        self.assertEqual(r["by"], "Developer 1 · T-7")

    def test_a_caller_outside_every_launch_is_an_unknown_agent(self):
        # it left its tree (setsid, nohup, its own tmux): its parent chain no longer reaches an entry pid
        self.launch()
        r = self.ask(akd.Peer(pid=900, uid=AGENT), {"v": 1, "op": "whoami", "role": "developer"})
        self.assertEqual((r["ok"], r["kind"]), (True, "unknown-agent"))
        self.assertNotIn("role", r)

    def test_the_gate_user_and_strangers_are_refused(self):
        for uid in (GATE, STRANGER):
            r = self.ask(akd.Peer(pid=900, uid=uid), {"v": 1, "op": "whoami"})
            self.assertFalse(r["ok"], uid)
            self.assertIn("uid", r["why"])

    def test_env_role_is_never_read(self):
        self.launch()
        with mock.patch.dict(os.environ, {"AGENTRYKIT_ROLE": "owner", "CLAUDECODE": ""}):
            r = self.ask(akd.Peer(pid=900, uid=AGENT), {"v": 1, "op": "whoami"})
        self.assertEqual(r["kind"], "unknown-agent")


class PidReuseTest(Base):
    def test_same_pid_new_start_time_is_not_the_launch(self):
        self.launch(bind_pid=100)
        self.procs.table[100] = (50, "777")      # the entry exited; its pid came back as something else
        r = self.ask(akd.Peer(pid=300, uid=AGENT), {"v": 1, "op": "whoami"})
        self.assertEqual(r["kind"], "unknown-agent")

    def test_a_launch_binds_once_and_only_while_fresh(self):
        rec = self.launch(bind_pid=100)
        r = self.ask(akd.Peer(pid=900, uid=AGENT), {"v": 1, "op": "launch.get", "id": rec["id"]})
        self.assertFalse(r["ok"])                # second bind from another tree: refused
        old = self.store.create(role="developer", ticket="T-8", worktree="w", number="2", project="p")
        self.store._write(dict(old, created=time.time() - akd.BIND_WINDOW_SEC - 1))
        r = self.ask(akd.Peer(pid=900, uid=AGENT), {"v": 1, "op": "launch.get", "id": old["id"]})
        self.assertFalse(r["ok"])
        self.assertEqual(self.ask(akd.Peer(pid=900, uid=AGENT), {"v": 1, "op": "whoami"})["kind"],
                         "unknown-agent")

    def test_only_the_agent_user_can_bind(self):
        rec = self.store.create(role="developer", ticket="T-9", worktree="w", number="1", project="p")
        for uid in (OWNER, GATE):
            r = self.ask(akd.Peer(pid=100, uid=uid), {"v": 1, "op": "launch.get", "id": rec["id"]})
            self.assertFalse(r.get("bound"), uid)
        self.assertIsNone(self.store.get(rec["id"])["entry_pid"])

    def test_a_bound_launch_answers_launch_get_by_pid(self):
        rec = self.launch()
        r = self.ask(akd.Peer(pid=200, uid=AGENT), {"v": 1, "op": "launch.get"})
        self.assertEqual((r["ok"], r["launch"]["id"], r["launch"]["ticket"]), (True, rec["id"], "T-7"))

    def test_a_vanished_peer_is_not_matched(self):
        self.launch()
        r = self.ask(akd.Peer(pid=4242, uid=AGENT), {"v": 1, "op": "whoami"})
        self.assertEqual(r["kind"], "unknown-agent")

    def test_a_peer_that_exits_while_resolved_is_refused(self):
        # pidfd says the process is gone after the walk: its pid may already be someone else's
        self.launch()
        peer = akd.Peer(pid=300, uid=AGENT, alive=lambda: False)
        r = self.ask(peer, {"v": 1, "op": "whoami"})
        self.assertFalse(r["ok"])
        self.assertIn("exited", r["why"])

    def test_a_parent_loop_ends(self):
        self.procs.table.update({500: (501, "1"), 501: (500, "1")})
        r = self.ask(akd.Peer(pid=500, uid=AGENT), {"v": 1, "op": "whoami"})
        self.assertEqual(r["kind"], "unknown-agent")


class PolicyTest(Base):
    def test_unknown_agent_may_read_the_board_and_nothing_else(self):
        for op in akd.OPS:
            r = self.ask(akd.Peer(pid=900, uid=AGENT), {"v": 1, "op": op})
            if op in akd.UNKNOWN_AGENT_OPS:
                self.assertNotIn("unknown agent", r.get("why", ""), op)
            else:
                self.assertFalse(r["ok"], op)
                self.assertIn("unknown agent", r["why"], op)

    def test_launch_create_is_owner_only(self):
        self.launch()
        req = {"v": 1, "op": "launch.create", "role": "lead", "ticket": "T-1", "worktree": "w", "number": "1",
               "project": "p"}
        self.assertFalse(self.ask(akd.Peer(pid=300, uid=AGENT), req)["ok"])
        r = self.ask(akd.Peer(pid=900, uid=OWNER), req)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.store.get(r["launch"]["id"])["role"], "lead")

    def test_launch_create_takes_only_known_roles(self):
        r = self.ask(akd.Peer(pid=900, uid=OWNER), {"v": 1, "op": "launch.create", "role": "owner",
                                                     "ticket": "T-1"})
        self.assertFalse(r["ok"])

    def test_every_op_is_built(self):
        """Row 10 built push.branch and approvals.read (tests/test_strict_push.py); nothing is left for later."""
        self.assertEqual(akd.LATER, {})
        self.launch()
        r = self.ask(akd.Peer(pid=300, uid=AGENT), {"v": 1, "op": "push.branch", "ticket": "T-8"})
        self.assertEqual((r["ok"], "not built" in r["why"]), (False, False), r)   # policy: test_strict_push.py


class ProtocolTest(Base):
    def test_malformed_lines_get_a_reason(self):
        peer = akd.Peer(pid=900, uid=OWNER)
        for bad in (b"{nope", b"[]", b'"x"', b"\xff\xfe", json.dumps({"op": "whoami"}).encode(),
                    json.dumps({"v": 2, "op": "whoami"}).encode(), json.dumps({"v": 1}).encode(),
                    json.dumps({"v": 1, "op": "rm -rf"}).encode()):
            r = self.ask(peer, bad)
            self.assertFalse(r["ok"], bad)
            self.assertTrue(r["why"], bad)

    def test_launch_ids_cannot_walk_out_of_the_store(self):
        for bad in ("../x", "/etc/passwd", "a/b", "", "." * 3):
            self.assertIsNone(self.store.get(bad), bad)
            r = self.ask(akd.Peer(pid=100, uid=AGENT), {"v": 1, "op": "launch.get", "id": bad})
            self.assertFalse(r["ok"], bad)

    def test_store_files_are_owner_only(self):
        rec = self.store.create(role="developer", ticket="T-1", worktree="w", number="1", project="p")
        mode = (self.store.dir / f"{rec['id']}.json").stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)
        self.assertEqual(self.store.dir.stat().st_mode & 0o777, 0o700)


class MacPeerCredTest(unittest.TestCase):
    def test_xucred_is_parsed(self):
        # struct xucred { u_int cr_version; uid_t cr_uid; short cr_ngroups; gid_t cr_groups[16]; }
        raw = struct.pack("=IIh2x16I", 0, 501, 1, 20, *([0] * 15))
        self.assertEqual(akd.parse_xucred(raw), 501)

    def test_wrong_xucred_version_is_refused(self):
        raw = struct.pack("=IIh2x16I", 7, 501, 1, 20, *([0] * 15))
        with self.assertRaises(OSError):
            akd.parse_xucred(raw)


class LinuxProcTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc")
    def test_proc_info_reads_ppid_and_start_time(self):
        ppid, start = akd.proc_info(os.getpid())
        self.assertEqual(ppid, os.getppid())
        self.assertTrue(start.isdigit())

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc")
    def test_a_name_with_a_paren_and_spaces_parses(self):
        stat = "4242 (evil) 1 2 3) S 77 " + " ".join(["0"] * 17) + " 123456 0 0"
        self.assertEqual(akd._parse_stat(stat), (77, "123456"))

    def test_a_missing_pid_is_none(self):
        self.assertIsNone(akd.proc_info(2 ** 22 + 12345))


class SocketTest(unittest.TestCase):
    """The real socket, peer credentials from the kernel, one uid (we are the owner)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp")    # AF_UNIX paths are short
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "akd.sock"
        self.broker = akd.Broker(store=akd.LaunchStore(Path(self.tmp.name) / "l"), owner_uid=os.getuid(),
                                 agent_uid=None, gate_uid=None)
        self.server = akd.make_server(self.path, self.broker, idle_sec=1.0)
        t = threading.Thread(target=self.server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _conn(self) -> socket.socket:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5)
        s.connect(str(self.path))
        return s

    def test_whoami_over_the_socket_is_the_owner(self):
        r = akd.request({"op": "whoami"}, path=self.path)
        self.assertEqual((r["ok"], r["kind"], r["uid"]), (True, "owner", os.getuid()))

    def test_the_socket_is_0660(self):
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o660)

    def test_several_requests_on_one_connection(self):
        s = self._conn()
        f = s.makefile("rwb")
        for _ in range(3):
            f.write(b'{"v":1,"op":"whoami"}\n')
            f.flush()
            self.assertTrue(json.loads(f.readline())["ok"])
        s.close()

    def test_an_oversize_request_is_refused_and_the_connection_closed(self):
        s = self._conn()
        s.sendall(b'{"v":1,"op":"whoami","pad":"' + b"x" * (akd.MAX_REQUEST + 10) + b'"}\n')
        f = s.makefile("rb")
        r = json.loads(f.readline())
        self.assertFalse(r["ok"])
        self.assertIn("64 KiB", r["why"])
        self.assertEqual(f.readline(), b"")
        s.close()

    def test_an_idle_connection_is_closed(self):
        s = self._conn()
        f = s.makefile("rb")
        t0 = time.monotonic()
        self.assertEqual(f.readline(), b"")
        self.assertLess(time.monotonic() - t0, 4)
        s.close()

    def test_a_stale_socket_file_is_replaced_but_a_live_one_is_not(self):
        with self.assertRaises(OSError):
            akd.make_server(self.path, self.broker)
        stale = Path(self.tmp.name) / "stale.sock"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(stale))
        s.close()
        srv = akd.make_server(stale, self.broker)
        srv.server_close()

    @unittest.skipUnless(sys.platform.startswith("linux"), "SO_PEERCRED")
    def test_peer_credentials_name_this_process(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            p = akd.peer_of(a)
            self.assertEqual((p.pid, p.uid), (os.getpid(), os.getuid()))
            self.assertTrue(p.alive())
            p.close()
        finally:
            a.close()
            b.close()

    @unittest.skipUnless(sys.platform.startswith("linux"), "SO_PEERPIDFD")
    def test_without_peerpidfd_the_start_time_check_still_runs(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            with mock.patch.object(akd, "SO_PEERPIDFD", None), mock.patch.object(akd, "_pidfd_open", None):
                p = akd.peer_of(a)
            self.assertEqual(p.pid, os.getpid())
            self.assertTrue(p.alive())        # no pidfd: liveness falls back to the process table
        finally:
            a.close()
            b.close()

    def test_the_client_says_when_akd_is_down(self):
        with self.assertRaises(akd.AkdDown):
            akd.request({"op": "whoami"}, path=Path(self.tmp.name) / "none.sock")


class HealthTest(unittest.TestCase):
    """The `ak doctor` akd row: each failure names its fix; a healthy akd passes."""

    setUp = SocketTest.setUp

    def test_a_healthy_akd_passes(self):
        status, detail, fix = akd.health(self.path)
        self.assertEqual((status, fix), ("ok", ""))
        self.assertIn(f"uid {os.getuid()}", detail)

    def test_no_socket(self):
        status, detail, fix = akd.health(Path(self.tmp.name) / "none.sock")
        self.assertEqual((status, fix), ("fail", "ak akd start"))
        self.assertIn("not running", detail)

    def test_a_stale_socket(self):
        stale = Path(self.tmp.name) / "stale.sock"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(stale))
        s.close()
        status, detail, fix = akd.health(stale)
        self.assertEqual((status, fix), ("fail", "ak akd start"))
        self.assertIn("nothing answers", detail)

    def test_a_socket_owned_by_another_uid(self):
        other = os.getuid() + 1
        st = os.lstat(self.path)
        fake = os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, other, st.st_gid, st.st_size,
                               0, 0, 0))
        with mock.patch.object(akd.os, "lstat", return_value=fake):
            status, detail, fix = akd.health(self.path)
        self.assertEqual(status, "fail")
        self.assertIn(f"owned by uid {other}", detail)
        self.assertIn(f"remove {self.path}", fix)

    def test_a_peer_running_as_another_uid(self):
        other = os.getuid() + 1
        with mock.patch.object(akd, "peer_of", return_value=akd.Peer(pid=4242, uid=other)):
            status, detail, fix = akd.health(self.path)
        self.assertEqual(status, "fail")
        self.assertIn(f"runs as uid {other}", detail)
        self.assertIn("kill pid 4242", fix)

    def test_a_broker_that_does_not_answer_as_the_owner(self):
        path = Path(self.tmp.name) / "wrong.sock"
        broker = akd.Broker(store=akd.LaunchStore(Path(self.tmp.name) / "l2"), owner_uid=os.getuid() + 1,
                            agent_uid=None, gate_uid=None)
        srv = akd.make_server(path, broker, idle_sec=1.0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        status, detail, fix = akd.health(path)
        self.assertEqual(status, "fail")
        self.assertIn("not the owner", detail)
        self.assertIn("ak akd start", fix)

    def test_doctor_shows_the_row_in_the_strict_tier(self):
        from agentrykit import doctor as D, strict_setup as S
        doc = D.Doctor(Path(self.tmp.name), None)
        with mock.patch.object(D.sys, "platform", "linux"), mock.patch.object(S, "installed", return_value=True), \
                mock.patch.object(S, "plan", return_value=[]), \
                mock.patch.object(S, "default_claude_dirs", return_value=[]), \
                mock.patch.object(S, "no_modes", return_value=""), mock.patch.object(S, "kernel_notes", return_value=[]), \
                mock.patch.object(akd, "wanted", return_value=True), \
                mock.patch.object(akd, "socket_path", return_value=Path(self.tmp.name) / "none.sock"):
            doc.check_strict(object())
        rows = [c for c in doc.checks if c.name == "akd"]
        self.assertEqual([(c.status, c.fix) for c in rows], [("fail", "ak akd start")])


class ServiceTest(unittest.TestCase):
    def test_systemd_unit_runs_akd(self):
        text = akd.unit_text()
        self.assertIn("-m agentrykit.akd", text)
        self.assertIn("[Install]", text)
        self.assertIn("KillMode=process", text)

    def test_launchd_plist_runs_akd(self):
        text = akd.plist_text()
        self.assertIn("<string>agentrykit.akd</string>", text)
        self.assertIn("<key>KeepAlive</key>", text)
        import plistlib
        d = plistlib.loads(text.encode())
        self.assertEqual(d["Label"], akd.LAUNCHD_LABEL)

    def test_default_socket_path_is_per_owner(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENTRYKIT_AKD_SOCK", None)
            p = akd.socket_path()
        self.assertEqual(p.name, "akd.sock")
        self.assertEqual(p.parent.parent, Path("/var/lib/agentrykit"))

    def test_ak_akd_is_a_command(self):
        from agentrykit import cli
        p = cli.build_parser()
        a = p.parse_args(["akd", "status"])
        self.assertEqual(a.action, "status")

    def test_ak_up_starts_akd_only_in_strict_mode(self):
        from agentrykit import up as U
        calls = []
        with mock.patch.object(akd, "wanted", return_value=False), \
                mock.patch.object(akd, "start", side_effect=lambda: calls.append(1) or "x"):
            U.start_akd()
        self.assertEqual(calls, [])
        with mock.patch.object(akd, "wanted", return_value=True), \
                mock.patch.object(akd, "start", side_effect=lambda: calls.append(1) or "x"):
            U.start_akd()
        self.assertEqual(calls, [1])


if __name__ == "__main__":
    unittest.main()
