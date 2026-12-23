"""Web v3 phase 1: child projects in the registry (BUILD.md 1a) and the read routes
/api/ticket and /api/list (1b)."""
import json
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_registry import Base  # noqa: E402
from test_web import CONFIG, TOKEN, WebBase  # noqa: E402

from agentrykit import board as B  # noqa: E402
from agentrykit import doctor as Dr  # noqa: E402
from agentrykit import registry as R  # noqa: E402
from agentrykit import util  # noqa: E402
from agentrykit import web  # noqa: E402


class ParentTest(Base):
    def setUp(self):
        super().setUp()
        self.vy = self.kit_only("atlas")
        self.con = self.kit_only("atlas-console")
        self.door = self.kit_only("atlas-door")
        self.ak_ = self.kit_only("agentrykit")
        for r in (self.vy, self.ak_):
            R.ensure(r)

    def test_round_trip_through_projects_toml(self):
        child, added = R.ensure(self.con, parent="atlas")
        self.assertTrue(added)
        self.assertEqual(child.parent, R.resolve("atlas").key)
        raw = tomllib.loads(R.path().read_text())
        self.assertEqual(raw["projects"][child.key]["parent"], R.resolve("atlas").key)
        self.assertNotIn("parent", raw["projects"][R.resolve("atlas").key])     # top level writes no field
        self.assertEqual({p.name: p.parent for p in R.load()}["atlas-console"], R.resolve("atlas").key)
        self.assertIsNone(R.set_parent("atlas-console", None).parent)
        self.assertNotIn("parent", tomllib.loads(R.path().read_text())["projects"][child.key])

    def test_cli_add_and_set(self):
        rc, out, err = self.ak("projects", "add", str(self.con), "--parent", "atlas")
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("under atlas", out)
        rc, out, _ = self.ak("projects", "add", str(self.door))
        self.assertIn("registered atlas-door", out)
        rc, out, err = self.ak("projects", "set", "atlas-door", "--parent", R.resolve("atlas").key)
        self.assertEqual((rc, out.strip()), (0, "atlas-door: under atlas"))
        rows = {r["name"]: r for r in json.loads(self.ak("projects", "list", "--json")[1])}
        self.assertEqual(rows["atlas-door"]["parent"], R.resolve("atlas").key)
        self.assertIsNone(rows["atlas"]["parent"])
        rc, out, _ = self.ak("projects", "set", "atlas-door", "--parent", "none")
        self.assertEqual((rc, out.strip()), (0, "atlas-door: a top-level project"))
        rc, _, err = self.ak("projects", "set", "atlas-door", "--parent", "nope")
        self.assertEqual(rc, 2)
        self.assertIn("no registered project", err)

    def test_refuses_self_cycle_and_a_second_level(self):
        R.ensure(self.con, parent="atlas")
        with self.assertRaisesRegex(R.RegistryError, "its own parent"):
            R.set_parent("atlas", "atlas")
        with self.assertRaisesRegex(R.RegistryError, "itself a child"):          # A -> B -> A
            R.set_parent("atlas", "atlas-console")
        with self.assertRaisesRegex(R.RegistryError, "itself a child"):         # depth 2
            R.ensure(self.door, parent="atlas-console")
        self.assertFalse(R.is_registered(self.door))                            # a refused add writes nothing
        with self.assertRaisesRegex(R.RegistryError, "has child projects"):     # a parent cannot go under another
            R.set_parent("atlas", "agentrykit")
        self.assertEqual({p.name: p.parent for p in R.load()},
                         {"agentrykit": None, "atlas": None, "atlas-console": R.resolve("atlas").key})

    def test_missing_parent_doctor_warns_and_relink_carries_children(self):
        R.ensure(self.con, parent="atlas")
        old = R.resolve("atlas").key
        moved = self.d / "atlas-moved"
        self.vy.rename(moved)
        R.rekey(old, moved)
        self.assertEqual(R.resolve("atlas-console").parent, R.resolve("atlas").key)    # children follow a move

        def checks():
            d = Dr.Doctor(self.con, None)
            d.check_registry()
            return {c.name: c for c in d.checks}
        self.assertNotIn("parent", checks())
        R.remove("atlas")
        c = checks()["parent"]
        self.assertEqual(c.status, "warn")
        self.assertIn("no longer registered", c.detail)
        self.assertTrue(R.missing_parent(R.resolve("atlas-console")))


class V3Base(WebBase):
    """Two more projects: a parent and its child, with tickets on both."""
    def setUp(self):
        super().setUp()
        for name, parent in (("atlas", None), ("atlas-console", "atlas")):
            root = self.repo(name)
            util.atomic_write(util.config_path(root), CONFIG % name)
            R.ensure(root, parent=parent)
            self.roots[name] = root
            self.boards[name] = B.Board(B.kit_state_dir(root))
        v, c = self.boards["atlas"], self.boards["atlas-console"]
        self.v1 = v.add("developer", "Door check-in names fingerprint entry", scope="Check-in note says fingerprint.",
                        priority="P0")["id"]
        v.update(self.v1, status="review", note="frames attached", ask_owner=True)
        self.v2 = v.add("developer", "Plate calculator rounding", priority="P2")["id"]
        self.v3 = v.add("qa", "P22 shots of Train tab")["id"]
        v.update(self.v3, status="done")
        self.c1 = c.add("developer", "Console: refund cut-off line")["id"]
        c.update(self.c1, status="blocked", note="which cut-off time? my default: 3 pm", ask_owner=True)
        self.c2 = c.add("ops", "Console: audit export", details="CSV with before/after")["id"]
        c.update(self.c2, status="in-progress")


class OverviewParentTest(V3Base):
    def test_overview_sends_parent_and_a_missing_one_is_top_level(self):
        st, data = self.req("GET", "/api/overview")
        self.assertEqual(st, 200)
        rows = {r["name"]: r for r in data["projects"]}
        self.assertEqual(rows["atlas-console"]["parent"], self.key("atlas"))
        self.assertIsNone(rows["atlas"]["parent"])
        self.assertIsNone(rows["acme-app"]["parent"])
        # the ticker's file cannot set a parent: the registry's answer wins
        f = web.home_dir() / "overview.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"at": "x", "projects": [{"key": self.key("acme-app"), "name": "acme-app",
                                                           "parent": self.key("atlas")}]}))
        self.assertIsNone(self.req("GET", "/api/overview")[1]["projects"][0]["parent"])
        f.unlink()
        R.remove("atlas")
        rows = {r["name"]: r for r in self.req("GET", "/api/overview")[1]["projects"]}
        self.assertIsNone(rows["atlas-console"]["parent"])

    def test_board_cards_carry_created(self):
        st, data = self.req("GET", f"/api/board/{self.key('atlas')}")
        self.assertEqual(st, 200)
        cards = [c for col in data["columns"] for c in col["cards"]]
        self.assertTrue(cards and all(c["created"] for c in cards))


class TicketRouteTest(V3Base):
    def test_waiting_ticket_has_fields_notes_and_the_ask(self):
        st, t = self.req("GET", f"/api/ticket/{self.key('atlas-console')}/{self.c1}")
        self.assertEqual(st, 200)
        self.assertEqual((t["ticket"], t["status"], t["project"], t["parent"]),
                         (self.c1, "blocked", "atlas-console", self.key("atlas")))
        self.assertTrue(t["needs_owner"])
        self.assertIn("which cut-off time", t["ask"])
        self.assertTrue(t["created"] and t["since"])
        self.assertEqual(t["files"], [])
        self.assertIsNone(t["decision"])
        self.assertFalse(t["forged"])
        texts = [(n["text"], n["machine"]) for n in t["notes"]]
        self.assertIn(("which cut-off time? my default: 3 pm", False), texts)
        self.assertTrue(any(m for _, m in texts))           # "added (new)" is the board's own line

    def test_any_ticket_and_no_ask_when_not_waiting(self):
        st, t = self.req("GET", f"/api/ticket/atlas-console/{self.c2}")      # a name works as for /api/board
        self.assertEqual(st, 200)
        self.assertEqual((t["status"], t["details"], t["ask"], t["needs_owner"]),
                         ("in-progress", "CSV with before/after", "", False))
        st, t = self.req("GET", f"/api/ticket/{self.key('atlas')}/{self.v3}")
        self.assertEqual((st, t["status"]), (200, "done"))

    def test_evidence_urls_and_branch_files(self):
        root = self.roots["atlas"]
        g = ["git", "-C", str(root), "-c", "user.email=a@example.invalid", "-c", "user.name=a"]
        util.run(g + ["checkout", "-q", "-b", "t1-shots"], check=True)
        (root / "door.txt").write_text("fingerprint\n")
        util.run(g + ["add", "door.txt"], check=True)
        util.run(g + ["commit", "-q", "-m", "door"], check=True)
        util.run(g + ["checkout", "-q", "main"], check=True)
        b = self.boards["atlas"]
        t = b.get(self.v1)
        t["branch"] = "t1-shots"
        b._write(t)
        st, t = self.req("GET", f"/api/ticket/{self.key('atlas')}/{self.v1}")
        self.assertEqual(st, 200)
        self.assertEqual(t["branch"], "t1-shots")
        self.assertEqual(t["files"], [{"file": "door.txt", "add": 1, "del": 0}])
        self.assertTrue(t["diff"].startswith("/api/diff/"))

    def test_unknown_traversal_and_auth(self):
        k = self.key("atlas")
        for path in (f"/api/ticket/{k}/T-999", f"/api/ticket/{k}/..%2F..%2Fx", f"/api/ticket/{k}/T-1%2F..",
                     "/api/ticket/nope/T-1", f"/api/ticket/{k}/..", f"/api/ticket/{k}"):
            st, body = self.req("GET", path)
            self.assertEqual(st, 404, path)
            self.assertIn("error", body)
        self.assertEqual(self.req("GET", f"/api/ticket/{k}/{self.v1}", token=None)[0], 403)
        self.assertEqual(self.req("GET", f"/api/ticket/{k}/{self.v1}", token="wrong")[0], 403)
        self.assertEqual(self.req("GET", f"/api/ticket/{k}/{self.v1}", host="evil.example:80")[0], 403)
        self.assertEqual(self.req("POST", f"/api/ticket/{k}/{self.v1}", body={})[0], 404)   # read-only


class ListRouteTest(V3Base):
    def ids(self, query: str = "") -> list[str]:
        st, data = self.req("GET", "/api/list" + query)
        self.assertEqual(st, 200, data)
        return [(r["project"], r["ticket"]) for r in data["items"]]

    def test_all_projects_with_total(self):
        st, data = self.req("GET", "/api/list")
        self.assertEqual(st, 200)
        self.assertEqual(data["total"], 5)
        self.assertEqual((data["sort"], data["dir"], data["limit"]), ("updated", "desc", 200))
        row = next(r for r in data["items"] if r["ticket"] == self.c1 and r["project"] == "atlas-console")
        self.assertEqual((row["parent"], row["status"], row["needs_owner"]), (self.key("atlas"), "blocked", True))
        self.assertTrue(row["created"] and row["updated"])

    def test_project_subtree_and_child_alone(self):
        parent = set(self.ids(f"?project={self.key('atlas')}"))
        self.assertEqual({p for p, _ in parent}, {"atlas", "atlas-console"})
        self.assertEqual(len(parent), 5)
        child = self.ids("?project=atlas-console")
        self.assertEqual({p for p, _ in child}, {"atlas-console"})
        self.assertEqual(self.req("GET", "/api/list?project=nope")[0], 404)

    def test_filters(self):
        self.assertEqual(set(self.ids("?status=blocked,review")),
                         {("atlas", self.v1), ("atlas-console", self.c1)})
        self.assertEqual(self.ids("?status=queued"), [("atlas", self.v2)])
        self.assertEqual(self.ids("?pri=P0"), [("atlas", self.v1)])
        self.assertEqual(self.ids("?role=ops"), [("atlas-console", self.c2)])
        self.assertEqual(set(self.ids("?mine=1")), {("atlas", self.v1), ("atlas-console", self.c1)})
        self.assertEqual(self.ids("?q=FINGERPRINT"), [("atlas", self.v1)])
        self.assertEqual(self.ids("?q=refund&project=atlas"), [("atlas-console", self.c1)])
        self.assertEqual(self.ids("?q=nothing-like-this"), [])

    def test_sort_dir_limit(self):
        st, data = self.req("GET", "/api/list?sort=priority&dir=asc&limit=2")
        self.assertEqual(st, 200)
        self.assertEqual(data["total"], 5)
        self.assertEqual(len(data["items"]), 2)
        self.assertEqual(data["items"][0]["priority"], "P0")
        st, data = self.req("GET", "/api/list?sort=priority&dir=desc")
        self.assertEqual(data["items"][0]["priority"], "P2")
        titles = [r["title"] for r in self.req("GET", "/api/list?sort=title")[1]["items"]]
        self.assertEqual(titles, sorted(titles, key=str.lower))
        for bad in ("sort=nope", "dir=up", "limit=0", "limit=201", "limit=x", "status=gone", "pri=P9"):
            st, body = self.req("GET", "/api/list?" + bad)
            self.assertEqual(st, 400, bad)
            self.assertIn("error", body)

    def test_auth(self):
        self.assertEqual(self.req("GET", "/api/list", token=None)[0], 403)
        self.assertEqual(self.req("GET", "/api/list", token=TOKEN + "x")[0], 403)
        self.assertEqual(self.req("GET", "/api/list", host=f"localhost.evil:{self.port}")[0], 403)
        self.assertEqual(self.req("POST", "/api/list", body={})[0], 404)
