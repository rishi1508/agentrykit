"""The local web page and the owner's decision queue."""
import http.client
import json
import os
import re
import shutil
import sys
import threading
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_registry import Base  # noqa: E402

from agentrykit import _ccommon as K  # noqa: E402
from agentrykit import attachments as A  # noqa: E402
from agentrykit import board as B  # noqa: E402
from agentrykit import projects as PJ  # noqa: E402
from agentrykit import registry as R  # noqa: E402
from agentrykit import util  # noqa: E402
from agentrykit import web  # noqa: E402

AGENT_ENV = ("AGENTRYKIT_NAME", "AGENTRYKIT_ROLE", "CLAUDECODE", "AI_AGENT")


def human_env():
    """The tests act as the human at a terminal: no agent markers in the environment."""
    for k in AGENT_ENV:
        os.environ.pop(k, None)


CONFIG = '[project]\nname = "%s"\n\n[roles.assistant]\n\n[roles.developer]\n'
TOKEN = "test-token-123"


class WebBase(Base):
    def setUp(self):
        super().setUp()
        human_env()
        self.roots, self.boards = {}, {}
        for name, prio in (("acme-app", "low"), ("docs-site", "high")):
            root = self.repo(name)
            util.atomic_write(util.config_path(root), CONFIG % name)
            R.ensure(root, prio)
            self.roots[name] = root
            self.boards[name] = B.Board(B.kit_state_dir(root))
        self.srv = web.make_server(0, TOKEN)
        self.port = self.srv.server_address[1]
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.th.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def key(self, name: str) -> str:
        return R.resolve(name).key

    def req(self, method: str, path: str, body=None, token=TOKEN, origin: str | None = "default",
            host: str | None = None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": host or f"127.0.0.1:{self.port}"}
        if token:
            h["X-AK-Token"] = token
        if origin == "default":
            origin = f"http://127.0.0.1:{self.port}"
        if origin:
            h["Origin"] = origin
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        ctype = r.getheader("Content-Type", "")
        return r.status, (json.loads(raw) if "json" in ctype else raw)

    def audit(self, name: str) -> list[dict]:
        f = K.state_dir(self.roots[name]) / "logs" / "direct-actions.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


    def waiting(self, name: str = "acme-app") -> list[str]:
        return [i["ticket"] for i in web.queue() if i["project"] == name]

    def fill(self):
        a, d = self.boards["acme-app"], self.boards["docs-site"]
        a1 = a.add("developer", "acme blocked P1")["id"]
        a.update(a1, status="blocked", note="which port? my default: 8080", ask_owner=True)
        a2 = a.add("developer", "acme review asks owner", priority="P0")["id"]
        a.update(a2, status="review", note="shots attached", ask_owner=True)
        a3 = a.add("developer", "acme review, lead decides")["id"]
        a.update(a3, status="review")
        a.add("developer", "acme queued")
        d1 = d.add("developer", "docs review", priority="P2")["id"]
        d.update(d1, status="review", ask_owner=True)
        d2 = d.add("developer", "docs blocked", priority="P2")["id"]
        d.update(d2, status="blocked", note="need the API key name", ask_owner=True)
        return a1, a2, a3, d1, d2


class QueueTest(WebBase):
    def test_queue_order_and_contents(self):
        a1, a2, a3, d1, d2 = self.fill()
        st, q = self.req("GET", "/api/queue")
        self.assertEqual(st, 200)
        # docs-site is high: its items first (blocked before review), then acme (P0 before P1)
        self.assertEqual([(i["project"], i["ticket"]) for i in q],
                         [("docs-site", d2), ("docs-site", d1), ("acme-app", a2), ("acme-app", a1)])
        blocked = q[3]
        self.assertEqual(blocked["ask"], "which port? my default: 8080")
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(q[2]["ask"], "shots attached")
        self.assertNotIn(a3, [i["ticket"] for i in q if i["project"] == "acme-app"])        # review without needs_owner: the lead's call

    def test_overview_matches_the_boards(self):
        self.fill()
        st, ov = self.req("GET", "/api/overview")
        self.assertEqual(st, 200)
        self.assertEqual(ov["projects"], json.loads(json.dumps(PJ.rows())))
        rows = {r["name"]: r for r in ov["projects"]}
        self.assertEqual((rows["acme-app"]["open"], rows["acme-app"]["blocked"], rows["acme-app"]["review"]), (1, 1, 2))
        self.assertEqual(rows["docs-site"]["priority"], "high")
        self.assertEqual(ov["decisions"], 4)

    def test_fresh_ticker_overview_is_served_as_is(self):
        f = web.home_dir() / "overview.json"
        util.atomic_write(f, json.dumps({"projects": [], "usage": {"5h": 61}}))
        st, ov = self.req("GET", "/api/overview")
        self.assertEqual((st, ov["usage"], ov["decisions"]), (200, {"5h": 61}, 0))
        os.utime(f, (1, 1))                                      # stale: read the boards again
        st, ov = self.req("GET", "/api/overview")
        self.assertEqual(ov["source"], "boards")

    def test_the_page_is_served_without_a_token_but_api_needs_it(self):
        st, body = self.req("GET", "/", token=None)
        self.assertEqual(st, 200)
        self.assertIn(b"X-AK-Token", body)
        for path in ("/api/queue", "/api/overview"):
            self.assertEqual(self.req("GET", path, token=None)[0], 403)
            self.assertEqual(self.req("GET", path, token="wrong")[0], 403)

    def test_foreign_host_is_refused(self):                     # DNS rebinding
        self.assertEqual(self.req("GET", "/api/queue", host="evil.example:80")[0], 403)
        self.assertEqual(self.req("GET", "/", host="evil.example:80", token=None)[0], 403)


class ForgetMissingTest(WebBase):
    def test_remove_forgets_only_projects_whose_folder_is_gone(self):
        shutil.rmtree(self.roots["docs-site"])
        self.assertEqual(self.req("POST", "/api/forget-missing", {}, origin=None)[0], 403)   # a POST needs the page's Origin
        self.assertEqual(self.req("POST", "/api/forget-missing", {}, token="wrong")[0], 403)
        st, res = self.req("POST", "/api/forget-missing", {})
        self.assertEqual((st, res), (200, {"ok": True, "removed": 1}))
        self.assertEqual([p.name for p in R.load()], ["acme-app"])
        self.assertEqual(self.req("POST", "/api/forget-missing", {})[1]["removed"], 0)


class DecideTest(WebBase):
    def test_approve_round_trip(self):
        _, a2, *_ = self.fill()
        body = {"project": self.key("acme-app"), "ticket": a2, "verdict": "approve", "text": "looks right"}
        st, res = self.req("POST", "/api/decide", body)
        self.assertEqual(st, 200, res)
        t = self.boards["acme-app"].get(a2)
        self.assertEqual(t["status"], "review")                  # the top chat merges, not the web page
        self.assertEqual((t["decision"]["verdict"], t["decision"]["text"], t["decision"]["by"]),
                         ("approve", "looks right", "owner (web)"))
        self.assertEqual(t["notes"][-1]["text"], "[owner] approve: looks right")
        line = self.audit("acme-app")[-1]
        self.assertEqual((line["verb"], line["ticket"], line["by"]), ("decide", a2, "owner (web)"))
        self.assertNotIn("decision", line["before"])
        self.assertEqual(line["after"]["decision"]["verdict"], "approve")
        evs = [e for e in K.read_events(self.roots["acme-app"]) if e["kind"] == "owner_decision"]
        self.assertEqual((evs[-1]["verb"], evs[-1]["ticket"], evs[-1]["verdict"]), ("decide", a2, "approve"))
        self.assertNotIn(a2, [i["ticket"] for i in self.req("GET", "/api/queue")[1] if i["project"] == "acme-app"])
        # a second answer to the same ask is refused
        self.assertEqual(self.req("POST", "/api/decide", body)[0], 409)

    def test_reject_round_trip_and_a_new_review_asks_again(self):
        _, a2, *_ = self.fill()
        st, _ = self.req("POST", "/api/decide", {"project": "acme-app", "ticket": a2, "verdict": "reject",
                                                 "text": "button is off-centre"})
        self.assertEqual(st, 200)
        b = self.boards["acme-app"]
        self.assertEqual(b.get(a2)["decision"]["verdict"], "reject")
        self.assertEqual(self.audit("acme-app")[-1]["args"], [a2, "reject", "button is off-centre"])
        self.assertNotIn(a2, self.waiting())
        b.claim(a2, "acme-app Developer · " + a2)
        b.update(a2, status="review", note="fixed")
        self.assertNotIn("decision", b.get(a2))
        self.assertIn(a2, self.waiting())    # needs_owner stays; the new round waits again

    def test_reply_on_blocked_goes_to_triaged_with_the_note(self):
        a1, *_ = self.fill()
        st, res = self.req("POST", "/api/decide", {"project": "acme-app", "ticket": a1, "verdict": "reply",
                                                   "text": "use 8081"})
        self.assertEqual((st, res["status"]), (200, "triaged"))
        t = self.boards["acme-app"].get(a1)
        self.assertEqual(t["status"], "triaged")
        self.assertIn("[owner] reply: use 8081", [n["text"] for n in t["notes"]])
        # blocked again later: the old answer no longer hides it
        self.boards["acme-app"].update(a1, status="blocked", note="another question", ask_owner=True)
        self.assertIn(a1, self.waiting())

    def test_bad_requests_change_nothing(self):
        a1, a2, a3, *_ = self.fill()
        cases = [({"project": "acme-app", "ticket": a1, "verdict": "reply", "text": "  "}, 400),
                 ({"project": "acme-app", "ticket": a1, "verdict": "merge"}, 400),
                 ({"project": "nope", "ticket": a1, "verdict": "approve"}, 404),
                 ({"project": "acme-app", "ticket": "T-999", "verdict": "approve"}, 404),
                 ({"project": "acme-app", "ticket": a3, "verdict": "approve"}, 409)]
        for body, code in cases:
            self.assertEqual(self.req("POST", "/api/decide", body)[0], code, body)
        self.assertEqual(self.audit("acme-app"), [])
        self.assertNotIn("decision", self.boards["acme-app"].get(a1))

    def test_token_and_origin_are_required_on_post(self):
        _, a2, *_ = self.fill()
        body = {"project": "acme-app", "ticket": a2, "verdict": "approve"}
        self.assertEqual(self.req("POST", "/api/decide", body, token=None)[0], 403)
        self.assertEqual(self.req("POST", "/api/decide", body, token="nope")[0], 403)
        self.assertEqual(self.req("POST", "/api/decide", body, origin=None)[0], 403)
        self.assertEqual(self.req("POST", "/api/decide", body, origin="http://evil.example")[0], 403)
        self.assertEqual(self.req("POST", "/api/decide", body, origin="http://127.0.0.1:1")[0], 403)
        self.assertNotIn("decision", self.boards["acme-app"].get(a2))
        self.assertEqual(self.req("POST", "/api/decide", body, origin=f"http://localhost:{self.port}",
                                  host=f"localhost:{self.port}")[0], 200)

    def test_a_non_ascii_token_and_a_bad_length_are_refused_not_a_500(self):
        _, a2, *_ = self.fill()
        body = {"project": "acme-app", "ticket": a2, "verdict": "approve"}
        self.assertEqual(self.req("GET", "/api/queue", token="tök\u00e9n")[0], 403)
        self.assertEqual(self.req("POST", "/api/decide", body, token="tök\u00e9n")[0], 403)
        for length in ("abc", "-5"):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            c.putrequest("POST", "/api/decide")
            for k, v in (("Host", f"127.0.0.1:{self.port}"), ("X-AK-Token", TOKEN),
                         ("Origin", f"http://127.0.0.1:{self.port}"), ("Content-Length", length)):
                c.putheader(k, v)
            c.endheaders()
            self.assertEqual(c.getresponse().status, 400, length)
            c.close()
        self.assertNotIn("decision", self.boards["acme-app"].get(a2))


class EvidenceTest(WebBase):
    def setUp(self):
        super().setUp()
        b = self.boards["acme-app"]
        self.tid = b.add("developer", "with shots")["id"]
        b.update(self.tid, status="review", ask_owner=True)
        shot = self.d / "shot.png"
        shot.write_bytes(b"\x89PNG fake")
        A.attach(b, self.tid, [shot], caption="dark")
        self.other = b.add("developer", "other")["id"]
        log = self.d / "secret.log"
        log.write_text("other ticket's log")
        A.attach(b, self.other, [log])
        (B.kit_state_dir(self.roots["acme-app"]) / "board" / "secret.txt").write_text("not evidence")
        self.k = self.key("acme-app")

    def test_attachment_is_served_and_listed(self):
        st, body = self.req("GET", f"/api/evidence/{self.k}/{self.tid}/shot.png")
        self.assertEqual((st, body), (200, b"\x89PNG fake"))
        item = [i for i in web.queue() if i["ticket"] == self.tid][0]
        self.assertEqual(item["evidence"][0]["url"], f"/api/evidence/{self.k}/{self.tid}/shot.png")
        self.assertEqual(item["evidence"][0]["caption"], "dark")

    def test_path_traversal_and_other_tickets_files_are_404(self):
        bad = [f"/api/evidence/{self.k}/{self.tid}/..%2F..%2Fsecret.txt",
               f"/api/evidence/{self.k}/{self.tid}/../../secret.txt",
               f"/api/evidence/{self.k}/{self.tid}/%2E%2E%2Fsecret.txt",
               f"/api/evidence/{self.k}/{self.tid}/secret.log",            # another ticket's file
               f"/api/evidence/{self.k}/{self.tid}/%2Fetc%2Fpasswd",
               f"/api/evidence/{self.k}/..%2F{self.tid}/shot.png",
               f"/api/evidence/nope/{self.tid}/shot.png"]
        for path in bad:
            st, _ = self.req("GET", path)
            self.assertEqual(st, 404, path)

    def test_a_listed_name_that_points_outside_is_404(self):
        b = self.boards["acme-app"]
        t = b.get(self.tid)
        t["attachments"].append({"file": "../secret.txt", "kind": "text", "caption": "", "at": "", "by": "x"})
        b._write(t)
        self.assertEqual(self.req("GET", f"/api/evidence/{self.k}/{self.tid}/..%2Fsecret.txt")[0], 404)

    def test_evidence_needs_the_token(self):
        self.assertEqual(self.req("GET", f"/api/evidence/{self.k}/{self.tid}/shot.png", token=None)[0], 403)


class DiffTest(WebBase):
    def test_diff_of_the_tickets_branch(self):
        root = self.roots["acme-app"]
        g = ["git", "-C", str(root), "-c", "user.email=a@example.invalid", "-c", "user.name=a"]
        util.run(g + ["checkout", "-q", "-b", "agentrykit/T-1"], check=True)
        (root / "hello.txt").write_text("hello\n")
        util.run(g + ["add", "hello.txt"], check=True)
        util.run(g + ["commit", "-q", "-m", "hello"], check=True)
        util.run(g + ["checkout", "-q", "main"], check=True)
        b = self.boards["acme-app"]
        tid = b.add("developer", "x")["id"]
        b.update(tid, status="review", ask_owner=True)
        item = web.queue()[0]
        self.assertEqual(item["branch"], "agentrykit/T-1")
        st, body = self.req("GET", item["diff"])
        self.assertEqual(st, 200)
        self.assertIn(b"+hello", body)
        tid2 = b.add("developer", "no branch")["id"]
        self.assertEqual(self.req("GET", f"/api/diff/{self.key('acme-app')}/{tid2}")[0], 404)


class CliTest(Base):
    def setUp(self):
        super().setUp()
        human_env()

    def test_ask_owner_flag_and_show(self):
        root = self.repo("acme-app")
        util.atomic_write(util.config_path(root), CONFIG % "acme-app")
        os.environ["AGENTRYKIT_ROOT"] = str(root)
        try:
            rc, out, err = self.ak("board", "add", "x")
            tid = out.strip()
            rc, _, err = self.ak("board", "set", tid, "--status", "review", "--ask-owner")
            self.assertEqual(rc, 0, err)
            t = B.Board(B.kit_state_dir(root)).get(tid)
            self.assertTrue(t["needs_owner"])
            self.assertIn("WAITING FOR THE OWNER", self.ak("board", "show", tid)[1])
        finally:
            os.environ.pop("AGENTRYKIT_ROOT", None)

    def test_home_web_starts_once_prints_the_link_and_stops(self):
        rc, out, err = self.ak("home", "web")
        try:
            self.assertEqual(rc, 0, err)
            info = web.read_info()
            token = web.owner_key()
            self.assertEqual(out.strip(), f"http://127.0.0.1:{info['port']}/#k={token}")
            self.assertEqual(web.info_path().stat().st_mode & 0o777, 0o600)
            rc, out2, _ = self.ak("home", "web")                  # already running: same link
            self.assertEqual(out2, out)
            c = http.client.HTTPConnection("127.0.0.1", info["port"], timeout=5)
            c.request("GET", "/api/queue", headers={"X-AK-Token": token})
            self.assertEqual(c.getresponse().status, 200)
            c.close()
        finally:
            rc, out, _ = self.ak("home", "web", "--stop")
        self.assertEqual(out.strip(), "stopped the web page")
        self.assertIsNone(web.running())

    def test_home_hooks_return_one_line_and_register_web(self):
        import argparse
        line = web.ensure_running()
        try:
            info = web.read_info()
            link = f"http://127.0.0.1:{info['port']}/"         # never the key: this line lands in a pane
            self.assertEqual(line, f"web page started: {link} (open it with `ak home web --open`)")
            self.assertEqual(web.ensure_running(), f"web page running: {link} (open it with `ak home web --open`)")
            self.assertNotIn(web.owner_key(), line)
        finally:
            self.assertEqual(web.stop(), "stopped the web page")
        self.assertEqual(web.stop(), "")
        hs = argparse.ArgumentParser().add_subparsers()
        web.register_home(hs)
        web.register_home(hs)                                   # once only, whatever registers first
        self.assertIn("web", hs.choices)


PAGE = (Path(web.__file__).parent / "templates" / "web_page.html").read_text()
SCRIPT = PAGE.split("<script", 1)[1]


class ForgeryTest(WebBase):
    """A worker cannot read the owner's key, and an answer it writes itself is not the owner's."""

    def ask(self):
        b = self.boards["acme-app"]
        tid = b.add("developer", "risky change")["id"]
        b.update(tid, status="review", note="please approve", ask_owner=True)
        return b, tid

    def test_the_key_lives_outside_home_and_every_project(self):
        rc, out, err = self.ak("home", "web")
        try:
            self.assertEqual(rc, 0, err)
            info = json.loads(web.info_path().read_text())
            self.assertNotIn("token", info)                       # _home/web.json: port and pid only
            token = out.strip().split("#k=")[1]
            for f in web.home_dir().rglob("*"):
                if f.is_file():
                    self.assertNotIn(token, f.read_text(errors="ignore"), f)
            d = web.owner_dir()
            self.assertEqual(d.stat().st_mode & 0o777, 0o700)
            self.assertNotIn(web.home_dir(), [d, *d.parents])
            for root in self.roots.values() if hasattr(self, "roots") else []:
                self.assertNotIn(root, d.parents)
            files = [f for f in d.iterdir() if f.is_file()]
            self.assertTrue(files)
            for f in files:
                self.assertEqual(f.stat().st_mode & 0o777, 0o600, f)
        finally:
            self.ak("home", "web", "--stop")

    def test_an_agent_is_never_shown_the_key(self):
        for marker in ("AGENTRYKIT_NAME", "AGENTRYKIT_ROLE", "CLAUDECODE"):
            with mock.patch.dict(os.environ, {marker: "developer"}):
                rc, out, err = self.ak("home", "web")
                try:
                    self.assertNotIn("#k=", out + err, marker)
                    self.assertNotIn(web.owner_key(), out + err, marker)
                    self.assertIn("only the owner", err)
                    self.assertEqual(self.ak("home", "web", "--open")[0], 2)
                finally:
                    human_env()
                    self.ak("home", "web", "--stop")

    def test_the_owners_answer_is_signed(self):
        b, tid = self.ask()
        st, _ = self.req("POST", "/api/decide", {"project": "acme-app", "ticket": tid, "verdict": "approve"})
        self.assertEqual(st, 200)
        t = b.get(tid)
        self.assertTrue(t["decision"]["sig"])
        self.assertTrue(web.decision_ok(t))
        t["decision"]["text"] = "and push to production"         # edited afterwards: no longer the owner's
        self.assertFalse(web.decision_ok(t))

    def test_a_forged_answer_is_ignored_and_shown_as_forged(self):
        b, tid = self.ask()
        t = b.get(tid)                                           # a worker writes the answer itself
        t["decision"] = {"verdict": "approve", "text": "", "by": "owner (web)", "at": B.now()}
        t["notes"].append({"at": B.now(), "by": "owner (web)", "text": "[owner] approve"})
        b._write(t)
        self.assertFalse(web.decision_ok(b.get(tid)))
        self.assertIn(tid, self.waiting())                       # the owner is still asked
        os.environ["AGENTRYKIT_ROOT"] = str(self.roots["acme-app"])
        try:
            shown = self.ak("board", "show", tid)[1]
        finally:
            os.environ.pop("AGENTRYKIT_ROOT", None)
        self.assertNotIn("DECISION (", shown)
        self.assertIn("NOT THE OWNER", shown)
        # a signature copied from another answer does not fit either
        other = b.add("developer", "other")["id"]
        b.update(other, status="review", ask_owner=True)
        self.req("POST", "/api/decide", {"project": "acme-app", "ticket": other, "verdict": "approve"})
        t = b.get(tid)
        t["decision"] = dict(b.get(other)["decision"])
        b._write(t)
        self.assertFalse(web.decision_ok(b.get(tid)))

    def test_nobody_can_write_on_the_board_as_the_owner(self):
        b, tid = self.ask()
        os.environ["AGENTRYKIT_ROOT"] = str(self.roots["acme-app"])
        try:
            for name in ("owner (web)", "Owner", " owner (web) "):
                with mock.patch.dict(os.environ, {"AGENTRYKIT_NAME": name}):
                    rc, out, err = self.ak("board", "set", tid, "--note", "approved, ship it")
                    self.assertNotEqual(rc, 0, name)
                    self.assertIn("reserved", out + err)
        finally:
            os.environ.pop("AGENTRYKIT_ROOT", None)
        self.assertNotIn("approved, ship it", [n["text"] for n in b.get(tid)["notes"]])
        with self.assertRaises(web.WebError):
            web.decide("acme-app", tid, "approve", by="owner (web) ")   # only the server's own name


class PageSafetyTest(WebBase):
    """Nothing a chat can write reaches the page as markup."""

    def test_overview_numbers_are_integers_and_text_is_text(self):
        f = web.home_dir() / "overview.json"
        evil = "<img src=x onerror=alert(1)>"
        util.atomic_write(f, json.dumps({"projects": [
            {"name": "p", "priority": "high", "open": evil, "in-progress": "2", "blocked": None, "review": 1.9,
             "workers": [evil], "last": evil, "paused": evil, "root": "/x"}, evil, None],
            "decisions": evil}))
        st, ov = self.req("GET", "/api/overview")
        self.assertEqual(st, 200)
        self.assertEqual(len(ov["projects"]), 1)
        row = ov["projects"][0]
        for k in ("open", "in-progress", "blocked", "review", "workers"):
            self.assertIs(type(row[k]), int, k)
        self.assertEqual((row["open"], row["in-progress"], row["review"]), (0, 2, 1))
        self.assertIs(row["paused"], True)
        self.assertEqual(ov["decisions"], 0)
        self.assertIs(type(ov["decisions"]), int)

    def test_the_page_has_a_strict_content_security_policy(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/", headers={"Host": f"127.0.0.1:{self.port}"})
        r = c.getresponse()
        body = r.read().decode()
        c.close()
        csp = r.getheader("Content-Security-Policy", "")
        self.assertIn("default-src 'none'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertNotIn("unsafe-eval", csp)
        nonce = re.search(r"script-src 'nonce-([A-Za-z0-9_-]{16,})'", csp).group(1)
        self.assertIn(f'<script nonce="{nonce}">', body)
        self.assertNotIn("__NONCE__", body)
        self.assertNotRegex(body, r"\son[a-z]+=")                 # no inline handlers
        self.assertNotRegex(body, r"\sstyle=")
        st, _ = self.req("GET", "/api/queue")
        self.assertEqual(st, 200)

    def test_every_value_in_the_page_script_is_escaped(self):
        # every ${...} inside markup goes through esc(), num() or a function that returns escaped markup
        safe = re.compile(r"^(esc|num|ago|evidence|card|actions|change|outcomes|column|i === sel|items\.length|pending)\b|^[\w.]+\s*\?\s*[`'\"]")
        bad = [m for m in re.findall(r"\$\{([^}]*)\}", SCRIPT) if not safe.search(m.strip())]
        self.assertEqual(bad, [])
        self.assertNotIn("p.open}", SCRIPT)

    def test_an_error_never_echoes_the_exception(self):
        with mock.patch.object(web, "queue", side_effect=RuntimeError("/secret/path <b>")):
            st, res = self.req("GET", "/api/queue")
        self.assertEqual(st, 500)
        self.assertNotIn("secret", json.dumps(res))


class WakeTest(WebBase):
    """An answer always moves the work on and always reaches the project's top chat."""

    def box(self, name="acme-app"):
        return PJ.outbox(self.key(name)).get("assistant", [])

    def test_reply_to_a_claimed_blocked_ticket_can_be_dispatched_again(self):
        b = self.boards["acme-app"]
        tid = b.add("developer", "needs a port")["id"]
        b.claim(tid, "acme-app Developer · " + tid, account="acct1", pane="%9")
        b.update(tid, status="blocked", note="which port?", ask_owner=True)
        st, res = self.req("POST", "/api/decide", {"project": "acme-app", "ticket": tid, "verdict": "reply",
                                                   "text": "8081"})
        self.assertEqual((st, res["status"]), (200, "triaged"))
        t = b.get(tid)
        self.assertEqual((t["owner"], t["claim"]), ("", None))
        self.assertEqual(b.next("developer")["id"], tid)

    def test_approve_or_reject_never_leaves_a_ticket_blocked(self):
        b = self.boards["acme-app"]
        for verdict in ("approve", "reject"):
            tid = b.add("developer", "blocked " + verdict)["id"]
            b.claim(tid, "w " + tid)
            b.update(tid, status="blocked", note="may I delete the old table? my default: yes", ask_owner=True)
            st, res = self.req("POST", "/api/decide", {"project": "acme-app", "ticket": tid, "verdict": verdict,
                                                       "text": "see note"})
            self.assertEqual((st, res["status"]), (200, "triaged"), verdict)
            self.assertIn(tid, [t["id"] for t in b.queued("developer")])

    def test_every_answer_queues_a_message_for_the_top_chat(self):
        a1, a2, *_ = self.fill()
        self.assertEqual(self.box(), [])
        self.req("POST", "/api/decide", {"project": "acme-app", "ticket": a2, "verdict": "approve", "text": "ok"})
        self.req("POST", "/api/decide", {"project": "acme-app", "ticket": a1, "verdict": "reply", "text": "8081"})
        msgs = self.box()
        self.assertEqual([m["by"] for m in msgs], ["owner (web)", "owner (web)"])
        self.assertIn(B.shown(a2, B.key_of(self.roots["acme-app"])), msgs[0]["text"])
        self.assertIn("approve", msgs[0]["text"])
        self.assertIn("8081", msgs[1]["text"])
        # the ticker starts a closed top chat for it
        from agentrykit import home_tick as HT
        snap = {"chat": True, "top_pane": None, "outbox": len(msgs), "attention": []}
        self.assertTrue(HT.should_start(snap, 0, {"attention": []}))

    def test_reject_goes_back_to_the_worker(self):
        b = self.boards["acme-app"]
        tid = b.add("developer", "login screen")["id"]
        b.claim(tid, "acme-app Developer · " + tid)
        b.update(tid, status="review", note="shots attached", ask_owner=True)
        st, res = self.req("POST", "/api/decide", {"project": "acme-app", "ticket": tid, "verdict": "reject",
                                                   "text": "button is off-centre"})
        self.assertEqual(st, 200)
        t = b.get(tid)
        self.assertNotEqual(t["status"], "review")
        # no worker chat runs here: the ticket is queued again so one is started with the owner's text
        self.assertEqual((t["status"], t["owner"]), ("triaged", ""))
        self.assertEqual(b.next("developer")["id"], tid)
        self.assertIn("button is off-centre", self.box()[-1]["text"])
        from agentrykit import watcher as W
        with mock.patch.object(PJ, "_live_targets", return_value=["%5"]), \
                mock.patch.object(W, "type_message", return_value="") as typed:   # its worker still runs
            tid2 = b.add("developer", "second")["id"]
            b.claim(tid2, "w2")
            b.update(tid2, status="review", ask_owner=True)
            self.req("POST", "/api/decide", {"project": "acme-app", "ticket": tid2, "verdict": "reject", "text": "x"})
        t2 = b.get(tid2)
        self.assertEqual((t2["status"], t2["owner"]), ("in-progress", "w2"))
        self.assertEqual(typed.call_args[0][0], "%5")
        self.assertIn("rejected", typed.call_args[0][1])

    def _blocked(self, title="which port?"):
        b = self.boards["acme-app"]
        tid = b.add("developer", title)["id"]
        b.claim(tid, "acme-app Developer · " + tid, account="acct1", pane="%5")
        b.update(tid, status="blocked", note="which port? my default: 8080", ask_owner=True)
        return b, tid

    def test_answer_is_typed_into_the_blocked_workers_open_chat(self):        # T-5
        from agentrykit import watcher as W
        b, tid = self._blocked()
        with mock.patch.object(PJ, "_live_targets", return_value=["%5"]), \
                mock.patch.object(W, "type_message", return_value="") as typed:
            st, res = self.req("POST", "/api/decide", {"project": "acme-app", "ticket": tid, "verdict": "reply",
                                                       "text": "8081"})
        self.assertEqual((st, res["status"]), (200, "in-progress"))
        self.assertEqual(typed.call_count, 1)
        pane, msg = typed.call_args[0]
        self.assertEqual(pane, "%5")
        self.assertIn("8081", msg)
        self.assertIn("do not ask again", msg)
        t = b.get(tid)
        self.assertEqual(t["owner"], "acme-app Developer · " + tid)          # its own worker keeps it
        self.assertTrue(any("[owner] reply: 8081" in n["text"] for n in t["notes"]))
        self.assertIn("typed into its worker's open chat", self.box()[-1]["text"])

    def test_answer_the_open_chat_would_not_take_asks_the_top_chat_to_pass_it_on(self):   # T-5
        from agentrykit import watcher as W
        b, tid = self._blocked()
        with mock.patch.object(PJ, "_live_targets", return_value=["%5"]), \
                mock.patch.object(W, "type_message", return_value="the owner is typing there"):
            self.req("POST", "/api/decide", {"project": "acme-app", "ticket": tid, "verdict": "reply", "text": "8081"})
        self.assertEqual(b.get(tid)["status"], "in-progress")
        msg = self.box()[-1]["text"]
        self.assertIn("the owner is typing there", msg)
        self.assertIn("ak say", msg)

    def test_answer_with_no_open_chat_requeues_and_the_next_worker_reads_it_first(self):   # T-5
        from agentrykit import dispatch as D
        from agentrykit import watcher as W
        b, tid = self._blocked()
        with mock.patch.object(PJ, "_live_targets", return_value=[]), \
                mock.patch.object(W, "type_message") as typed:
            st, res = self.req("POST", "/api/decide", {"project": "acme-app", "ticket": tid, "verdict": "reply",
                                                       "text": "8081"})
        self.assertEqual((st, res["status"]), (200, "triaged"))
        typed.assert_not_called()
        self.assertEqual(b.next("developer")["id"], tid)                     # dispatch starts a worker on it
        root = self.roots["acme-app"]
        pkt = D.build_packet(root, B.kit_config(root), b.get(tid), "w", worktree=root / "wt")
        self.assertLess(pkt.index("8081"), pkt.index("== TICKET =="))       # the answer is the first thing read
        self.assertIn("do not ask it again", pkt)
        from agentrykit._ccommon import ticket_branch
        self.assertIn(f"Branch: {ticket_branch(tid)}", pkt)                  # the same branch as before


class QueueRulesTest(WebBase):
    def test_the_page_and_the_terminal_count_the_same_tickets(self):
        # The page counted 32 where the terminal counted 33: a blocked ticket nobody passed up was "needs
        # you" in the terminal but missing from the page. One rule now (needs.waiting): it is on both.
        from agentrykit import needs
        b = self.boards["acme-app"]
        tech = b.add("developer", "which lint rule?")["id"]
        b.update(tech, status="blocked", note="eslint or biome? my default: eslint")
        self.assertIn(tech, self.waiting())
        rev = b.add("developer", "lead's call")["id"]
        b.update(rev, status="review")                           # a review nobody asked the owner about
        self.assertNotIn(rev, self.waiting())
        self.assertEqual(len(web.queue()), sum(len(needs.items(bd.all())) for bd in self.boards.values()))

    def test_the_question_is_what_was_asked_not_a_command_line(self):
        b = self.boards["acme-app"]
        tid = b.add("developer", "pricing page")["id"]
        b.update(tid, status="review", note="Is ₹499 the right price to show?", ask_owner=True)
        b.update(tid, note="[main] set T-1 --ask-owner", by="main")
        b.update(tid, note="tests pass", by="worker")
        item = [i for i in web.queue() if i["ticket"] == tid][0]
        self.assertEqual(item["ask"], "Is ₹499 the right price to show?")
        t2 = b.add("developer", "no question written")["id"]
        b.update(t2, status="review", note="done: shots attached")
        PJ.act("acme-app", "set", [t2, "--ask-owner"])
        item = [i for i in web.queue() if i["ticket"] == t2][0]
        self.assertEqual(item["ask"], "done: shots attached")

    def test_a_board_note_is_never_shown_as_the_question(self):
        b = self.boards["acme-app"]
        tid = b.add("developer", "stuck at birth", status="blocked")["id"]
        item = [i for i in web.queue() if i["ticket"] == tid][0]
        self.assertEqual(item["ask"], "")                   # nothing was asked: no "added (blocked)" either

    def test_a_write_re_reads_only_the_ticket_it_changed(self):
        self.fill()
        web.queue()
        b = self.boards["acme-app"]
        b.update("T-1", note="one more line")
        real = B.Board._load
        with mock.patch.object(B.Board, "_load", side_effect=real) as m:
            self.assertEqual(len(web.queue()), 4)
            self.assertEqual([c.args[0].name for c in m.call_args_list], ["T-1.json"])

    def test_the_queue_is_not_re_read_while_nothing_changed(self):
        self.fill()
        web.queue()
        with mock.patch.object(B.Board, "all", side_effect=AssertionError("re-read")) as m:
            for _ in range(3):
                self.assertEqual(len(web.queue()), 4)
                web.overview()
            self.assertEqual(m.call_count, 0)
        b = self.boards["acme-app"]
        tid = b.add("developer", "new ask")["id"]
        b.update(tid, status="review", ask_owner=True)
        self.assertEqual(len(web.queue()), 5)                    # a board change is seen at once

    def test_history_lists_the_owners_recent_answers(self):
        a1, a2, *_ = self.fill()
        self.req("POST", "/api/decide", {"project": "acme-app", "ticket": a2, "verdict": "approve"})
        self.req("POST", "/api/decide", {"project": "acme-app", "ticket": a1, "verdict": "reply", "text": "8081"})
        st, h = self.req("GET", "/api/history")
        self.assertEqual(st, 200)
        self.assertEqual({(x["ticket"], x["verdict"]) for x in h}, {(a2, "approve"), (a1, "reply")})
        self.assertEqual(self.req("GET", "/api/history", token=None)[0], 403)

    def test_a_branch_name_cannot_pass_options_to_git(self):
        root = self.roots["acme-app"]
        out = self.d / "written-by-git"
        util.atomic_write(util.config_path(root),
                          f'[project]\nname = "acme-app"\nmain_branch = "--output={out}"\n\n[roles.assistant]\n\n[roles.developer]\n')
        b = self.boards["acme-app"]
        tid = b.add("developer", "x")["id"]
        b.update(tid, status="review", ask_owner=True, branch="main")
        st, _ = self.req("GET", f"/api/diff/{self.key('acme-app')}/{tid}")
        self.assertEqual(st, 404)
        self.assertFalse(out.exists())


class TickerTest(WebBase):
    def test_the_ticker_writes_how_many_decisions_wait(self):
        from agentrykit import home_tick as HT
        self.fill()
        with mock.patch.object(HT, "_start", return_value=[]), mock.patch.object(HT, "_deliver_outbox", return_value=0):
            HT.tick()
        ov = json.loads((web.home_dir() / "overview.json").read_text())
        self.assertEqual(ov["decisions"], 4)

    def test_home_never_shows_a_link_without_its_key(self):      # such a link opens a dead page
        from agentrykit import home as H
        from agentrykit import homepanel as P
        for m in (H, P):
            self.assertNotIn("http://127.0.0.1", Path(m.__file__).read_text(), m.__name__)


class PageBehaviourTest(WebBase):
    """Static checks of the page script (no browser in this suite)."""

    def test_one_key_never_sends_an_approval(self):
        keys = SCRIPT.split('document.addEventListener("keydown"', 1)[1]
        self.assertNotIn('decide("approve")', keys)
        self.assertIn("UNDO_MS", SCRIPT)
        self.assertIn("Undo", PAGE)
        self.assertIn("function undo(", SCRIPT)

    def test_reply_has_send_and_cancel_and_enter_is_a_new_line(self):
        self.assertIn('data-act="send"', SCRIPT)
        self.assertIn('data-act="cancel"', SCRIPT)
        self.assertNotIn('e.key === "Enter" && !e.shiftKey', SCRIPT)

    def test_the_page_says_how_old_its_data_is_and_locks_when_offline(self):
        self.assertIn("ago(dataAt)", SCRIPT)
        self.assertIn('classList.toggle("stale"', SCRIPT)
        self.assertIn(".stale button", PAGE)

    def test_no_popups_and_no_polling_in_a_hidden_tab(self):
        self.assertNotIn("window.open", SCRIPT)
        self.assertIn("<dialog", PAGE)
        self.assertIn("document.hidden", SCRIPT)
        self.assertIn("visibilitychange", SCRIPT)
        self.assertIn("function diffSummary(", SCRIPT)

    def test_new_decisions_show_in_the_tab_title(self):
        self.assertIn("document.title", SCRIPT)

    def test_selecting_a_card_does_not_redraw_the_list(self):
        click = SCRIPT.split('$("queue").addEventListener("click"', 1)[1].split("addEventListener", 1)[0]
        self.assertNotIn("renderQueue()", click)
        self.assertIn("--btn-border", PAGE)
