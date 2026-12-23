"""A page the owner can reach and act on."""
import http.client
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
from test_web import PAGE, SCRIPT, TOKEN, WebBase, human_env  # noqa: E402
from test_registry import Base  # noqa: E402

from agentrykit import board as B  # noqa: E402
from agentrykit import registry as R  # noqa: E402
from agentrykit import owner  # noqa: E402
from agentrykit import util  # noqa: E402
from agentrykit import web  # noqa: E402


class StableKeyTest(Base):
    """The link keeps working across restarts until the owner rotates the key."""

    def setUp(self):
        super().setUp()
        human_env()
        at_terminal = mock.patch.object(owner, "_tty", return_value=True)     # the owner at their own terminal
        at_terminal.start()
        self.addCleanup(at_terminal.stop)

    def test_a_restart_keeps_the_key_and_rotate_makes_a_new_one(self):
        rc, first, err = self.ak("home", "web")
        try:
            self.assertEqual(rc, 0, err)
            self.ak("home", "web", "--stop")
            rc, again, err = self.ak("home", "web")
            self.assertEqual(rc, 0, err)
            self.assertEqual(again, first)                       # same key after a restart
            old = web.owner_key()
            rc, out, err = self.ak("home", "web", "--rotate-key")
            self.assertEqual(rc, 0, err)
            new = web.owner_key()
            self.assertNotEqual(new, old)
            self.assertIn(f"#k={new}", out)
            info = web.running()
            self.assertIsNotNone(info)                          # the page runs on with the new key
            for key, want in ((old, 403), (new, 200)):
                c = http.client.HTTPConnection("127.0.0.1", info["port"], timeout=30)
                c.request("GET", "/api/queue", headers={"X-AK-Token": key, "Host": f"127.0.0.1:{info['port']}"})
                self.assertEqual(c.getresponse().status, want)
                c.close()
        finally:
            self.ak("home", "web", "--stop")

    def test_an_agent_cannot_rotate_the_key(self):
        web._secret("web.key")
        old = web.owner_key()
        with mock.patch.dict(os.environ, {"AGENTRYKIT_ROLE": "developer"}):
            rc, out, err = self.ak("home", "web", "--rotate-key")
        self.assertNotEqual(rc, 0)
        self.assertEqual(web.owner_key(), old)
        self.assertNotIn(old, out + err)

    def test_rotating_the_sign_key_ends_the_trust_in_old_decisions(self):
        t = {"id": "T-1", "created": "x"}
        d = {"verdict": "approve", "text": "ok", "by": web.OWNER_BYS[0] if web.OWNER_BYS else "owner", "at": "now"}
        d["sig"] = web._sign(t, d)
        self.assertTrue(web.decision_ok(dict(t, decision=d)))
        rc, out, err = self.ak("home", "web", "--rotate-sign-key")
        self.assertEqual(rc, 0, err)
        self.assertFalse(web.decision_ok(dict(t, decision=d)), "an answer signed with the old key no longer counts")
        d["sig"] = web._sign(t, d)
        self.assertTrue(web.decision_ok(dict(t, decision=d)), "the new key signs again")

    def test_an_agent_cannot_rotate_the_sign_key(self):
        web._sign({"id": "T-1"}, {})
        before = (web.owner_dir() / "sign.key").read_text()
        with mock.patch.dict(os.environ, {"AGENTRYKIT_ROLE": "developer"}):
            rc, out, err = self.ak("home", "web", "--rotate-sign-key")
        self.assertNotEqual(rc, 0)
        self.assertEqual((web.owner_dir() / "sign.key").read_text(), before)


class OpenOnHomeTest(Base):
    """`ak home` puts the page in front of a person, once, without a terminal step."""

    def setUp(self):
        super().setUp()
        human_env()
        at_terminal = mock.patch.object(owner, "_tty", return_value=True)     # the owner at their own terminal
        at_terminal.start()
        self.addCleanup(at_terminal.stop)
        os.environ.pop("AGENTRYKIT_NO_BROWSER", None)

    def tearDown(self):
        web.stop()
        super().tearDown()

    def test_bare_ak_never_opens_a_browser_unless_asked(self):
        # bare `ak` opened a real browser without asking. Opening is opt in now.
        web.start()
        with mock.patch("webbrowser.open", return_value=True) as wb, mock.patch("sys.stdin.isatty", return_value=True):
            self.assertEqual(web.open_page(), "")
        wb.assert_not_called()
        self.assertIn("ak home web --open", web.ensure_running())     # the line Home prints says how

    def test_open_page_opens_the_keyed_link_for_a_person_only(self):
        R.set_home("open_browser", "1")
        info = web.start()
        with mock.patch("webbrowser.open", return_value=True) as wb, mock.patch("sys.stdin.isatty", return_value=True):
            line = web.open_page()
        wb.assert_called_once_with(web.url(info))
        self.assertIn("#k=", wb.call_args[0][0])
        self.assertEqual(line, "opened the web page in your browser")
        self.assertNotIn(web.owner_key(), line)
        with mock.patch("webbrowser.open") as wb, mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertEqual(web.open_page(), "")
        wb.assert_not_called()
        with mock.patch("webbrowser.open") as wb, mock.patch.dict(os.environ, {"AGENTRYKIT_NO_BROWSER": "1"}):
            self.assertEqual(web.open_page(), "")
        wb.assert_not_called()
        R.set_home("open_browser", "0")
        with mock.patch("webbrowser.open") as wb:
            self.assertEqual(web.open_page(), "")
        wb.assert_not_called()
        R.set_home("open_browser", "1")
        with mock.patch("webbrowser.open") as wb, mock.patch("sys.stdin.isatty", return_value=False):
            self.assertEqual(web.open_page(), "")   # a script, cron or systemd start: no person to show it to
        wb.assert_not_called()

    def test_home_up_calls_open_page_only_when_it_creates_the_session(self):
        from agentrykit import home as H
        src = Path(H.__file__).read_text()
        self.assertIn('_hooks("open_page")', src)
        up = src.split("def up(", 1)[1].split("\ndef ", 1)[0]
        self.assertLess(up.index("created = not has_session()"), up.index('_hooks("open_page")'))
        self.assertTrue(up.split('_hooks("open_page")', 1)[0].rstrip().endswith("if created:                      # Home just started: put the page in front of a person\n        for f in"))


class LanTest(Base):
    """Opt-in LAN pairing; loopback stays the default."""

    def setUp(self):
        super().setUp()
        human_env()
        at_terminal = mock.patch.object(owner, "_tty", return_value=True)     # the owner at their own terminal
        at_terminal.start()
        self.addCleanup(at_terminal.stop)

    def _serve(self, **kw):
        srv = web.make_server(0, TOKEN, **kw)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        return srv, srv.RequestHandlerClass.port

    def _get(self, port, host, token=TOKEN):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)   # a loaded gate can be slow to answer
        c.request("GET", "/api/queue", headers={"Host": host, "X-AK-Token": token})
        st = c.getresponse().status
        c.close()
        return st

    def test_loopback_is_the_default_and_refuses_a_lan_host(self):
        srv, port = self._serve()
        self.assertEqual(srv.server_address[0], "127.0.0.1")
        self.assertEqual(self._get(port, f"192.168.1.5:{port}"), 403)

    def test_lan_mode_keeps_loopback_and_accepts_only_its_own_lan_host(self):
        srv, port = self._serve(lan_host="192.168.1.5")
        self.assertEqual(srv.server_address[0], "127.0.0.1")       # never 0.0.0.0
        lan = web.lan_key(create=True)
        self.assertEqual(self._get(port, f"192.168.1.5:{port}", token=lan), 200)
        self.assertEqual(self._get(port, f"127.0.0.1:{port}"), 200)
        self.assertEqual(self._get(port, f"evil.example:{port}", token=lan), 403)   # DNS rebinding still refused
        self.assertEqual(self._get(port, f"192.168.1.5:{port}", token="nope"), 403)

    def test_the_lan_side_listens_on_the_lan_address_only(self):
        ip = web.lan_ip()
        if not ip:
            self.skipTest("no network address on this machine")
        srv = web.make_server(0, TOKEN, lan_host=ip)
        lsrv = web.lan_server(srv)
        self.addCleanup(lambda: (srv.server_close(), lsrv.server_close()))
        self.assertEqual(srv.server_address[0], "127.0.0.1")
        self.assertEqual(lsrv.server_address, (ip, srv.server_address[1]))

    def test_the_lan_link_has_its_own_key_that_expires(self):
        srv, port = self._serve(lan_host="192.168.1.5")
        host = f"192.168.1.5:{port}"
        k = web.lan_key(create=True)
        self.assertNotEqual(k, TOKEN)
        self.assertEqual(self._get(port, host, token=k), 200)
        self.assertEqual(self._get(port, host, token=TOKEN), 403)            # the home key never works off-machine
        (web.owner_dir() / "lan.key").write_text(f"{k} {int(time.time()) - 1}\n")   # 12 hours on
        self.assertEqual(self._get(port, host, token=k), 403)
        self.assertEqual(web.lan_key(), "")
        self.assertNotEqual(web.lan_key(create=True), k)                     # `ak home web --lan` makes a new one

    def test_lan_link_and_warning(self):
        info = {"port": 4321, "pid": os.getpid(), "lan": "192.168.1.5"}
        web._secret("web.key")
        k = web.lan_key(create=True)
        self.assertEqual(web.url(info, lan=True), f"http://192.168.1.5:4321/#k={k}")
        self.assertEqual(web.url(info), f"http://127.0.0.1:4321/#k={web.owner_key()}")
        with mock.patch.dict(os.environ, {"AI_AGENT": "x"}):
            self.assertNotIn("#k=", web.url(info, lan=True))

    def test_cli_lan_then_local(self):
        if not web.lan_ip():
            self.skipTest("no network address on this machine")
        try:
            rc, out, err = self.ak("home", "web", "--lan")
            self.assertEqual(rc, 0, err)
            info = web.running()
            self.assertTrue(info.get("lan"))
            self.assertIn(f"http://{info['lan']}:{info['port']}/#k=", out)
            self.assertIn("same Wi-Fi", out + err)                 # says who can use it, and how to revoke
            self.assertIn("--rotate-key", out + err)
            self.assertIn("plain http", out + err)
            self.assertIn("12 hours", out + err)
            k = out.split(f"http://{info['lan']}:{info['port']}/#k=", 1)[1].split()[0]
            self.assertEqual(self._get(info["port"], f"{info['lan']}:{info['port']}", token=k), 200)   # page alive
            c = http.client.HTTPConnection(info["lan"], info["port"], timeout=30)                  # LAN socket
            c.request("GET", "/api/queue", headers={"Host": f"{info['lan']}:{info['port']}", "X-AK-Token": k})
            self.assertEqual(c.getresponse().status, 200)
            c.close()
            rc, out, err = self.ak("home", "web", "--local")
            self.assertEqual(rc, 0, err)
            self.assertFalse(web.running().get("lan"))
        finally:
            self.ak("home", "web", "--stop")


class DecisionCardTest(WebBase):
    """Polish 3: who asks, how long ago, what each answer does, a plain summary, the change in numbers."""

    def test_a_card_says_who_asks_and_what_each_answer_does(self):
        a = self.boards["acme-app"]
        tid = a.add("developer", "Pay with UPI", scope="Add UPI to checkout so shoppers can pay by phone.")["id"]
        a.update(tid, status="blocked", owner="Dev 2", note="Razorpay or Cashfree? my default: Razorpay",
                 ask_owner=True)
        it = [i for i in web.queue() if i["ticket"] == tid][0]
        self.assertEqual(it["who"], "Dev 2")
        self.assertTrue(it["asked"])
        self.assertEqual(it["summary"], "Add UPI to checkout so shoppers can pay by phone.")
        self.assertIn("Dev 2", it["if_reply"])
        self.assertIn("back", it["if_reject"])
        self.assertEqual(it["if_approve"], "")                  # a blocked ticket cannot be approved

        r = a.add("developer", "New logo")["id"]
        a.update(r, status="review", note="ready", ask_owner=True)
        it = [i for i in web.queue() if i["ticket"] == r][0]
        self.assertEqual(it["who"], "developer")                # nobody holds it: the role asks
        self.assertIn("main", it["if_approve"])
        self.assertIn("back", it["if_reject"])

    def test_a_card_counts_the_change_without_opening_the_diff(self):
        root = self.roots["acme-app"]
        a = self.boards["acme-app"]
        tid = a.add("developer", "Change")["id"]
        util.run(["git", "-C", str(root), "checkout", "-q", "-b", "feat"])
        (root / "a.txt").write_text("one\ntwo\n")
        util.run(["git", "-C", str(root), "add", "a.txt"])
        util.run(["git", "-C", str(root), "-c", "user.email=a@example.invalid", "-c", "user.name=a", "commit", "-qm", "a"])
        util.run(["git", "-C", str(root), "checkout", "-q", "-"])
        a.update(tid, status="review", note="look", ask_owner=True)
        t = a.get(tid)
        t["branch"] = "feat"
        a._write(t)
        it = [i for i in web.queue() if i["ticket"] == tid][0]
        self.assertEqual(it["files"], [{"file": "a.txt", "add": 2, "del": 0}])

    def test_the_page_shows_the_card_parts(self):
        for part in ("it.who", "it.summary", "it.if_approve", "it.if_reject", "it.if_reply", "it.files",
                     "it.asked"):
            self.assertIn(part, SCRIPT)
        self.assertIn("If you approve", SCRIPT)


class BoardTest(WebBase):
    """A visual board per project."""

    def test_board_columns(self):
        a1, a2, a3, d1, d2 = self.fill()
        a = self.boards["acme-app"]
        done = a.add("developer", "shipped")["id"]
        a.update(done, status="done")
        st, b = self.req("GET", f"/api/board/{self.key('acme-app')}")
        self.assertEqual(st, 200)
        self.assertEqual(b["project"], "acme-app")
        cols = {c["status"]: [x["ticket"] for x in c["cards"]] for c in b["columns"]}
        self.assertEqual(list(cols), ["queued", "in-progress", "blocked", "review", "done"])
        self.assertEqual(cols["blocked"], [a1])
        self.assertEqual(sorted(cols["review"]), sorted([a2, a3]))
        self.assertEqual(cols["done"], [done])
        self.assertEqual(len(cols["queued"]), 1)
        card = [c for c in b["columns"] if c["status"] == "review"][0]["cards"]
        self.assertTrue(any(x["needs_owner"] for x in card))
        st, _ = self.req("GET", f"/api/board/{self.key('acme-app')}", token="nope")
        self.assertEqual(st, 403)
        st, _ = self.req("GET", "/api/board/no-such")
        self.assertEqual(st, 404)

    def test_the_page_draws_the_board(self):
        self.assertIn('id="board"', PAGE)
        self.assertIn("/api/board/", SCRIPT)


class NotifyAndDiffPageTest(WebBase):
    """Be told of a new decision, and read its diff."""

    def test_desktop_notification_is_asked_for_on_a_click_never_on_load(self):
        self.assertIn("new Notification(", SCRIPT)
        ask = SCRIPT.split("Notification.requestPermission", 1)[0].rsplit("addEventListener", 1)[1]
        self.assertIn('"click"', ask)
        self.assertIn('id="notify"', PAGE)

    def test_a_plain_http_page_says_why_it_cannot_notify(self):
        self.assertIn('id="notify-off"', PAGE)
        nb = SCRIPT.split("function notifyButton(", 1)[1].split("\n", 1)[0]
        self.assertIn("isSecureContext", nb)                          # shown only where the browser refuses
        self.assertIn(" hidden>", PAGE.split('id="notify-off"', 1)[1].split("\n", 1)[0])   # never on load
        self.assertIn("https", PAGE.split('id="notify-off"', 1)[1].split("</", 1)[0])

    def test_the_diff_is_split_by_file_with_line_numbers(self):
        show = SCRIPT.split("function showDiff(", 1)[1].split("\nfunction ", 1)[0]
        self.assertIn('"details"', show)
        self.assertIn("row(a++, b++", show)                      # old and new line numbers on every line
        self.assertIn('el("span", "ln"', SCRIPT)

    def test_phone_push_has_a_design(self):
        doc = Path(web.__file__).resolve().parents[1] / "docs" / "PHONE-PUSH.md"
        self.assertTrue(doc.is_file())


HARNESS = r"""
let now = 0; const timers = [], sent = [], shown = [];
function setTimeout(f, ms) { timers.push({f, at: now + ms}); return timers.length - 1; }
function clearTimeout(h) { if (timers[h]) timers[h].f = null; }
function advance(ms) {
  const end = now + ms;
  for (;;) {
    const due = timers.filter((t) => t.f && t.at <= end).sort((a, b) => a.at - b.at)[0];
    if (!due) break;
    now = due.at; const f = due.f; due.f = null; f();
  }
  now = end;
}
function isStale() { return false; }
function toast(t) { shown.push(t); }
function renderQueue() {}
function refresh() {}
function id(it) { return it.key + "/" + it.ticket; }
function api(path, body) { sent.push(body.ticket + "@" + now); return Promise.resolve(); }
const UNDO_MS = 5000;
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class UndoTimersTest(unittest.TestCase):
    """A second quick answer sent the first at once, cutting its Undo short. Runs the
    page's own decide/undo/flush under node with a fake clock."""

    def run_js(self, steps: str) -> list:
        state = next(ln for ln in SCRIPT.splitlines() if ln.startswith("let items = []"))
        funcs = "// An answer is not sent at once" + SCRIPT.split("// An answer is not sent at once", 1)[1].split(
            "\nfunction mark(", 1)[0]
        js = (HARNESS + state + "\n" + funcs + "\nitems = [{ticket: 'T-1', key: 'k', status: 'review'},"
              " {ticket: 'T-2', key: 'k', status: 'review'}, {ticket: 'T-3', key: 'k', status: 'review'}];\n"
              + steps + "\nconsole.log(JSON.stringify(sent));\n")
        r = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_each_answer_keeps_its_own_five_seconds(self):
        sent = self.run_js('decide("approve"); advance(1000); decide("approve"); advance(3999);')
        self.assertEqual(sent, [])                        # 4.999 s after the first: nothing sent yet
        sent = self.run_js('decide("approve"); advance(1000); decide("approve"); advance(6000);')
        self.assertEqual(sent, ["T-1@5000", "T-2@6000"])

    def test_undo_takes_back_the_latest_and_the_first_still_goes(self):
        sent = self.run_js('decide("approve"); advance(1000); decide("approve"); undo(); advance(10000);'
                           'if (items.length !== 2) throw new Error("not put back: " + items.length);')
        self.assertEqual(sent, ["T-1@5000"])

    def test_leaving_the_page_sends_everything_held(self):
        sent = self.run_js('decide("approve"); decide("approve"); flush(true);')
        self.assertEqual(sorted(sent), ["T-1@0", "T-2@0"])
