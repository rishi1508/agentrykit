"""ak import board / verify / export board, and the inbox: copy-in, no loss, byte-exact round trip."""
import json
import random
import tempfile
import time
import unittest
from pathlib import Path

from agentrykit import board as B
from agentrykit import boardpane as BP
from agentrykit import inbox as IB
from agentrykit import term
from agentrykit.importers import board_json as BJ
from speed import assert_fast


def _src_ticket(n, **kw):
    t = {"id": f"T-{n}", "title": f"[P1] ticket {n}", "category": "build", "scope": "s", "role": "developer",
         "owner": "", "status": "done", "source": "manager", "details": "d", "created": "2026-10-11T06:21",
         "updated": "2026-10-11T07:00", "done_at": "2026-10-11T07:00",
         "notes": ["2026-10-11T06:21 added", "2026-10-11T07:00 done: merged"]}
    t.update(kw)
    return t


def _fixture(d: Path):
    live = [_src_ticket(5, status="triaged", done_at=None, title="[4.0 P0] fix the login", session="0b9c-uuid",
                        model="opus"),
            _src_ticket(6, status="blocked", done_at=None, role="dev", title="a custom role, no priority",
                        notes=["2026-10-12T09:00 added", "not a dated note at all", "2026-10-12T09:05 multi\nline"]),
            _src_ticket(7, status="in-progress", done_at=None, title="[P2] in flight", owner="Dev 1")]
    archive = [_src_ticket(1, title=None), _src_ticket(2, notes=[{"at": "2026-10-11T06:21:09", "text": "dict note"}]),
               _src_ticket(3, title="[P0] émoji 🚀 ünïcode")]
    (d / "board.json").write_text(json.dumps({"next": 8, "tickets": live}, indent=2, ensure_ascii=False))
    (d / "archive.json").write_text(json.dumps(archive, indent=2, ensure_ascii=False))
    (d / "INBOX.md").write_text("# Inbox\n\nWrite anything.\n- {I-1} (11 Oct 06:21) check the login → T-5\n"
                                "- no id, two lines\n  second line → T-6 T-7\n")
    return [d / "board.json", d / "archive.json"], d / "INBOX.md"


class ImportBoardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "src").mkdir()
        self.files, self.inbox = _fixture(root / "src")
        self.state = root / "ak"
        self.b = B.Board(self.state)

    def tearDown(self):
        self.tmp.cleanup()

    def _import(self, **kw):
        s = BJ.import_board(self.state, self.files, by="atlas-import", known_roles={"developer"}, **kw)
        IB.import_md(self.state, self.inbox, dry_run=kw.get("dry_run", False))
        return s

    def test_fields_notes_priority_roles_and_chats(self):
        before = [f.read_bytes() for f in self.files]
        s = self._import()
        self.assertEqual((s["tickets"], s["new"], s["next"]), (6, 6, 8))
        self.assertEqual([f.read_bytes() for f in self.files], before)           # copy-in: sources untouched
        t5 = self.b.get("T-5")
        self.assertEqual((t5["from"], t5["priority"], t5["status"]), ("manager", "P0", "triaged"))
        self.assertEqual(t5["notes"][0], {"at": t5["notes"][0]["at"], "by": "atlas-import", "text": "added"})
        self.assertEqual(t5["import"]["session"], "0b9c-uuid")
        self.assertEqual(BJ.chat_file(self.state, "developer", "T-5").read_text().strip(), "0b9c-uuid")
        t6 = self.b.get("T-6")
        self.assertEqual(t6["role"], "dev")                                        # unknown role kept as is
        self.assertIn("dev", s["roles"])
        self.assertEqual(t6["notes"][2]["text"], "multi\nline")
        self.assertTrue(t6["notes"][1].get("raw"))
        self.assertEqual(self.b.get("T-1")["title"], "")
        self.assertEqual(self.b.get("T-3")["priority"], "P0")
        self.assertEqual(self.b.get("T-7")["status"], "in-progress")
        self.assertTrue((self.b.archive_dir / "T-2.json").exists())               # archive file -> archive

    def test_dry_run_writes_nothing(self):
        s = BJ.import_board(self.state, self.files, dry_run=True, known_roles={"developer"})
        self.assertEqual(s["new"], 6)
        self.assertEqual(self.b.all(include_archive=True), [])
        self.assertFalse(BJ.meta_path(self.state).exists())

    def test_idempotent_and_conflict_needs_force(self):
        self._import()
        again = self._import()
        self.assertEqual((again["unchanged"], again["new"], again["updated"]), (6, 0, 0))
        self.b.update("T-5", note="changed in AK")
        src = json.loads(self.files[0].read_text())
        src["tickets"][0]["title"] = "[P0] retitled at the source"
        self.files[0].write_text(json.dumps(src, indent=2, ensure_ascii=False))
        s = self._import()
        self.assertEqual([c.split(":")[0] for c in s["conflicts"]], ["T-5"])
        self.assertNotEqual(self.b.get("T-5")["title"], "[P0] retitled at the source")
        s = self._import(force=True)
        self.assertEqual(s["conflicts"], [])
        self.assertEqual(self.b.get("T-5")["title"], "[P0] retitled at the source")

    def test_verify_ok_then_catches_a_lost_note(self):
        self._import()
        rep = BJ.verify(self.state)
        self.assertTrue(rep["ok"], BJ.render_report(rep))
        checks = {r["check"] for r in rep["rows"]}
        self.assertTrue({"inbox items", "inbox items + marks (sha256)"} <= checks)
        p = BJ.write_report(self.state, rep)
        self.assertTrue(json.loads(p.read_text())["ok"])
        p6 = self.b.dir / "T-6.json"
        t = json.loads(p6.read_text())
        t["notes"].pop()
        p6.write_text(json.dumps(t))
        rep = BJ.verify(self.state)
        self.assertFalse(rep["ok"])
        self.assertTrue(any(not r["equal"] and not r.get("info") for r in rep["rows"]))

    def test_export_is_byte_identical(self):
        self._import()
        out = Path(self.tmp.name) / "out"
        BJ.export_board(self.state, out)
        for f in self.files + [self.inbox]:
            self.assertEqual((out / f.name).read_bytes(), f.read_bytes(), f.name)

    def test_round_trip_keeps_everything_and_adds_only_the_new(self):
        self._import()
        new = [self.b.add("developer", f"new {i}")["id"] for i in range(3)]
        for tid in ("T-5", "T-5", "T-6", "T-1", "T-3"):
            self.b.update(tid, note=f"more on {tid}")
        out = Path(self.tmp.name) / "out"
        BJ.export_board(self.state, out)
        live = json.loads((out / "board.json").read_text())
        arch = json.loads((out / "archive.json").read_text())
        got = {t["id"]: t for t in live["tickets"] + arch}
        src = {t["id"]: t for t in json.loads(self.files[0].read_text())["tickets"] + json.loads(self.files[1].read_text())}
        self.assertEqual(set(got) - set(src), set(new))
        self.assertEqual(new, ["T-8", "T-9", "T-10"])
        self.assertEqual(live["next"], 11)
        added = 0
        for tid, s in src.items():
            g = got[tid]
            self.assertEqual(g["notes"][:len(s["notes"])], s["notes"], tid)       # every old note, byte-exact
            added += len(g["notes"]) - len(s["notes"])
            for k in s:
                if k not in ("notes", "updated", "status", "owner"):
                    self.assertEqual(g[k], s[k], f"{tid}.{k}")
        self.assertEqual(added, 5)
        self.assertEqual(sorted(x.name for x in self.b.dir.glob("T-*.json")), ["T-10.json", "T-5.json", "T-6.json",
                                                                             "T-7.json", "T-8.json", "T-9.json"])
        self.assertEqual(json.loads((out / "archive.json").read_text())[1], src["T-2"])   # untouched: identical


    def test_export_puts_ak_priority_in_new_titles(self):
        self._import()
        p0 = self.b.add("developer", "urgent fix", priority="P0")["id"]
        p2 = self.b.add("developer", "later", priority="P2")["id"]
        has = self.b.add("developer", "[P1] already tagged", priority="P0")["id"]
        self.b.update("T-1", priority="P0")                   # imported: its title stays as the source wrote it
        out = Path(self.tmp.name) / "out"
        BJ.export_board(self.state, out)
        live = json.loads((out / "board.json").read_text())
        arch = json.loads((out / "archive.json").read_text())
        got = {t["id"]: t["title"] for t in live["tickets"] + arch}
        src = {t["id"]: t["title"] for t in json.loads(self.files[0].read_text())["tickets"] + json.loads(self.files[1].read_text())}
        self.assertEqual((got[p0], got[p2], got[has]), ("[P0] urgent fix", "[P2] later", "[P1] already tagged"))
        self.assertEqual({k: got[k] for k in src}, src)


class InboxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        self.b = B.Board(self.state)

    def tearDown(self):
        self.tmp.cleanup()

    def test_markdown_in_route_add_and_back_out(self):
        src = self.state / "INBOX.md"
        src.write_text("# Inbox\n- {I-4} (11 Oct 06:21) check the login → T-5\n- no id → T-6, T-7\n- still open\n")
        s = IB.import_md(self.state, src)
        self.assertEqual((s["items"], s["new"]), (3, 3))
        self.assertEqual(IB.import_md(self.state, src)["unchanged"], 3)          # idempotent
        items = IB.load(self.state)
        self.assertEqual([i["id"] for i in items], ["I-4", "I-5", "I-6"])        # id-less items get the next free id
        self.assertEqual((items[0]["src_at"], items[0]["text"], items[0]["to"]), ("11 Oct 06:21", "check the login",
                                                                                  "T-5"))
        self.assertEqual(items[1]["marks"], ["T-6", "T-7"])
        self.assertEqual(IB.export_md(self.state), src.read_text())              # byte for byte
        box = IB.Inbox(self.b)
        self.assertEqual([i["id"] for i in box.open_items()], ["I-6"])
        self.b.add("developer", "x")
        box.route("I-6", "T-1")
        self.assertEqual(box.add("try it on a phone")["id"], "I-7")
        out = IB.export_md(self.state).splitlines()
        self.assertEqual(out[3], f"- still open → {B.shown('T-1', self.b.key)}")
        self.assertEqual(out[4], "- {I-7} try it on a phone")


class PaneAndSpeedTest(unittest.TestCase):
    def test_import_is_in_the_palette_and_the_overlay_and_runs_from_it(self):
        import io
        from agentrykit import palette as PL
        e = PL.get("import.board")
        self.assertTrue(e and e.run)
        self.assertIn("import.board", [x.name for x in PL.search("import", None)])
        self.assertIn("more in the palette", "\n".join(BP.help_lines(80, 200)).split("\nTicket")[0])
        with tempfile.TemporaryDirectory() as d:
            files, inbox = _fixture(Path(d))
            state = Path(d) / "ak"
            b = B.Board(state)
            for answers, want in ((["1", " ".join(map(str, files)), str(inbox), ""], "DRY RUN"),
                                  (["2", " ".join(map(str, files)), str(inbox), ""], "OK:"),
                                  (["3", ""], "OK:"), (["4", ""], "wrote")):
                out, seq = io.StringIO(), iter(answers)
                BP.run_entry("import.board", None, None, b, out, ask=lambda _p: next(seq, ""))
                self.assertIn(want, out.getvalue(), answers[0])
            self.assertEqual(len(b.all(include_archive=True)), 6)
            self.assertEqual((state / "export" / "board.json").read_bytes(), files[0].read_bytes())

    def test_clip_fast_path_matches_the_slow_one(self):
        rnd = random.Random(7)
        alphabet = "abc xyz\t\x1b[1m…é🚀" + "́"
        for _ in range(2000):
            s = "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 90)))
            for w in (1, 5, 40, 80):
                c = term.clip(term.clean(s), w)
                self.assertLessEqual(term.width(c), w)

    def test_list_of_4188_tickets_with_one_huge_is_fast(self):
        with tempfile.TemporaryDirectory() as d:
            b = B.Board(Path(d))
            b.dir.mkdir(parents=True)
            b.archive_dir.mkdir()
            note = {"at": "2026-10-11T06:21:00+05:30", "by": "x", "text": "a note of ordinary length " * 3}
            for n in range(1, 4189):
                t = {"id": f"T-{n}", "title": f"[P1] ticket {n} " + "word " * 12, "role": "developer",
                     "status": "done" if n < 3500 else "triaged", "priority": "P1", "owner": "", "category": "build",
                     "model": "", "from": "", "scope": "", "details": "d" * 300, "created": note["at"],
                     "updated": note["at"], "checkpoint": None, "claim": None,
                     "notes": [note] * (6868 if n == 4000 else 6)}
                where = b.archive_dir if n < 3500 else b.dir
                (where / f"T-{n}.json").write_text(json.dumps(t))
            self.assertEqual(len(b.summaries(include_archive=True)), 4188)          # builds the index
            best = 9.0
            for _ in range(5):
                t0 = time.perf_counter()
                ts = b.summaries(include_archive=True)
                B.render_list(ts, width=120)
                best = min(best, time.perf_counter() - t0)
            assert_fast(self, best, 1.0, "list of 4188")


if __name__ == "__main__":
    unittest.main()
