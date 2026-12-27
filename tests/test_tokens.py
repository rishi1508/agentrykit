import contextlib
import io
import json
import os
import time
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import tokens
from agentrykit._ccommon import iso, now
from agentrykit.cli import main


def ts(hours_ago: float) -> str:
    import datetime as dt
    return iso(now() - dt.timedelta(hours=hours_ago))


def user(sid, text, t):
    return {"type": "user", "sessionId": sid, "timestamp": t,
            "message": {"role": "user", "content": text}}


def asst(sid, mid, model, t, i=0, o=0, cw=0, cr=0):
    return {"type": "assistant", "sessionId": sid, "timestamp": t,
            "message": {"id": mid, "model": model, "usage": {
                "input_tokens": i, "output_tokens": o,
                "cache_creation_input_tokens": cw, "cache_read_input_tokens": cr}}}


def write(path: Path, objs, extra_lines=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fh:
        for o in objs:
            fh.write(json.dumps(o) + "\n")
        for line in extra_lines:
            fh.write(line + "\n")


class TokensTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "repo"
        self.root.mkdir()
        self.state = base / "state"
        self.proj = base / "acct" / "projects" / tokens.slug(self.root)
        self.env = {k: os.environ.get(k) for k in ("AGENTRYKIT_STATE", "AGENTRYKIT_ROOT")}
        os.environ["AGENTRYKIT_STATE"] = str(self.state)
        os.environ["AGENTRYKIT_ROOT"] = str(self.root)
        # Session A: developer on T-12, opus; m1 streamed twice (last wins), one malformed line.
        write(self.proj / "sa.jsonl", [
            user("sa", "acme-app Developer · T-12 build the thing", ts(2)),
            asst("sa", "m1", "claude-opus-5-5", ts(2), i=10, o=1, cw=1000, cr=0),
            asst("sa", "m1", "claude-opus-5-5", ts(2), i=100, o=1000, cw=1000, cr=0),
            asst("sa", "m2", "claude-opus-5-5", ts(1), i=0, o=0, cw=0, cr=1_000_000),
            asst("sa", "m9", "<synthetic>", ts(1), i=5000, o=5000),
        ], extra_lines=["{not json", ""])
        # Sub-agent of session A: haiku, inherits role/ticket.
        write(self.proj / "sa" / "subagents" / "agent-1.jsonl", [
            user("sa", "Look for the config loader", ts(1)),
            asst("sa", "s1", "claude-haiku-4-5", ts(1), i=1_000_000, o=0),
        ])
        # Session B: content list form, no ' · ' -> role unknown; sonnet; old (3 days ago).
        write(self.proj / "sb.jsonl", [
            {"type": "user", "sessionId": "sb", "timestamp": ts(72),
             "message": {"content": [{"type": "text", "text": "Please fix ACME-7 now"}]}},
            asst("sb", "b1", "claude-sonnet-4-5", ts(72), i=1_000_000, o=1_000_000),
        ])

    def tearDown(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def recs(self, since=None):
        return {r["id"]: r for r in tokens.scan([self.proj], since)}

    def test_rescan_reads_only_new_bytes(self):   # the home tick re-scanned every transcript each pass
        from unittest import mock
        first = self.recs()
        with mock.patch.object(tokens, "_open", wraps=open) as op:
            self.assertEqual(self.recs(), first)
            self.assertEqual(op.call_count, 0)        # nothing changed -> no file opened
            with (self.proj / "sa.jsonl").open("a") as fh:
                fh.write(json.dumps(asst("sa", "m3", "claude-opus-5-5", ts(0.5), o=7)) + "\n")
                fh.write(json.dumps(asst("sa", "m4", "claude-opus-5-5", ts(0.4), o=8))[:20])  # half-written line
            r = self.recs()
            self.assertEqual(op.call_count, 1)
        self.assertEqual(r["m3"]["output"], 7)
        self.assertNotIn("m4", r)
        self.assertEqual(r["m3"]["role"], "Developer")
        self.assertIsNone(r["m3"]["first_ctx"])
        with (self.proj / "sa.jsonl").open("a") as fh:   # the rest of the half line arrives
            fh.write(json.dumps(asst("sa", "m4", "claude-opus-5-5", ts(0.4), o=8))[20:] + "\n")
        self.assertEqual(self.recs()["m4"]["output"], 8)

    def test_rescan_after_rewrite_or_delete(self):
        self.recs()
        write(self.proj / "sa.jsonl", [user("sa", "acme-app QA · T-13 check", ts(1)),
                                        asst("sa", "n1", "claude-opus-5-5", ts(1), o=3)])
        r = self.recs()
        self.assertNotIn("m1", r)
        self.assertEqual((r["n1"]["role"], r["n1"]["ticket"]), ("QA", "T-13"))
        with (self.proj / "sa.jsonl").open("w") as fh:   # rewritten in place, longer than before
            fh.write(json.dumps(user("sa", "acme-app QA · T-14 recheck", ts(1))) + "\n")
            for i in range(9):
                fh.write(json.dumps(asst("sa", f"k{i}", "claude-opus-5-5", ts(1), o=i)) + "\n")
        r = self.recs()
        self.assertEqual(sorted(k for k in r if k[0] in "nk"), [f"k{i}" for i in range(9)])
        self.assertEqual(r["k1"]["ticket"], "T-14")
        (self.proj / "sb.jsonl").unlink()
        self.assertNotIn("b1", self.recs())
        self.assertNotIn(str(self.proj / "sb.jsonl"), tokens._FILES)

    def test_since_skips_files_not_written_since(self):   # old transcripts are neither read nor kept
        old = time.time() - 3 * 86400
        os.utime(self.proj / "sb.jsonl", (old, old))
        self.assertIn("b1", self.recs())   # no `since`: every file counts
        self.assertIn(str(self.proj / "sb.jsonl"), tokens._FILES)
        self.assertEqual(sorted(self.recs("24h")), ["m1", "m2", "m9", "s1"])
        self.assertNotIn(str(self.proj / "sb.jsonl"), tokens._FILES)   # dropped, not kept in memory

    def test_only_the_period_asked_for_stays_in_memory(self):
        """A chat of weeks, written to today: the ticker kept all its replies, 340 MB over a day's chats."""
        from unittest import mock
        write(self.proj / "sa.jsonl", [user("sa", "acme-app Developer · T-12", ts(900))]
              + [asst("sa", f"o{i}", "claude-opus-5-5", ts(900 - i), o=1) for i in range(800)]
              + [asst("sa", f"n{i}", "claude-opus-5-5", ts(9 - i), o=1) for i in range(5)])
        kept = lambda: [e[2] for e in tokens._FILES[str(self.proj / "sa.jsonl")][3] if e[0] == "r"]   # noqa: E731
        want = {k: v for k, v in self.recs().items() if v["ts"] >= ts(24)}      # everything read and kept
        with mock.patch.object(tokens, "_FILES", {}), mock.patch.dict(tokens._KEEP, sec=0.0):
            self.assertEqual(self.recs("24h"), want)
            self.assertEqual(kept(), ["o0"] + [f"n{i}" for i in range(5)])
            self.assertEqual(len([k for k in self.recs() if k[0] == "o"]), 800)     # a longer period: read again
            self.assertEqual(self.recs("24h"), want)
            self.assertEqual(len(kept()), 805)                      # and kept, so two callers never take turns reading
        with mock.patch.object(tokens, "_FILES", {}), mock.patch.dict(tokens._KEEP, sec=0.0):
            self.recs("24h")
            now = time.time()
            with mock.patch.object(tokens.time, "time", return_value=now + 20 * 3600):
                tokens._events(self.proj / "sa.jsonl", False, now - 4 * 3600)
            self.assertEqual(kept(), ["o0"])                        # a day later: today's old replies are let go

    def test_dedupe_and_costs(self):
        r = self.recs()
        self.assertEqual(sorted(r), ["b1", "m1", "m2", "m9", "s1"])
        self.assertEqual((r["m1"]["input"], r["m1"]["output"]), (100, 1000))
        self.assertAlmostEqual(r["m1"]["usd"], (100 * 4 + 1000 * 20 + 1000 * 5) / 1e6)
        self.assertAlmostEqual(r["m2"]["usd"], 0.2)  # opus 5.5 cache read: $0.20/M
        self.assertEqual(r["m9"]["usd"], 0.0)
        self.assertAlmostEqual(r["s1"]["usd"], 1.0)
        self.assertAlmostEqual(r["b1"]["usd"], 18.0)

    def test_opus_and_sonnet_5_6_and_5_5_use_their_own_prices(self):
        m = {"input": 1_000_000, "output": 1_000_000, "cache_w": 1_000_000, "cache_r": 1_000_000}
        for model in ("claude-opus-5-6", "claude-opus-5-5"):
            self.assertEqual(tokens.cost(model, m), (4.0 + 20.0 + 5.0 + 0.2, False))
        for model in ("claude-sonnet-5-6", "claude-sonnet-5-5"):
            self.assertEqual(tokens.cost(model, m), (2.0 + 10.0 + 2.5 + 0.1, False))
        self.assertEqual(tokens.cost("claude-opus-4-8", m)[0], 5.0 + 25.0 + 6.25 + 0.5)

    def test_unknown_model_and_price_override(self):
        usd, unknown = tokens.cost("mystery-1", {"input": 1_000_000})
        self.assertEqual((usd, unknown), (5.0, True))
        prices = tokens.price_table({"tokens": {"prices": {"mystery": [1, 1, 1, 1]}}})
        self.assertEqual(tokens.cost("mystery-1", {"input": 1_000_000}, prices), (1.0, False))

    def test_attribution(self):
        r = self.recs()
        self.assertEqual((r["m1"]["role"], r["m1"]["ticket"]), ("Developer", "T-12"))
        self.assertEqual((r["s1"]["role"], r["s1"]["ticket"], r["s1"]["subagent"]), ("Developer", "T-12", True))
        self.assertFalse(r["m1"]["subagent"])
        self.assertEqual((r["b1"]["role"], r["b1"]["ticket"]), ("unknown", "ACME-7"))

    def test_first_call_context(self):
        r = self.recs()
        self.assertEqual(r["m1"]["first_ctx"], 1100)
        self.assertIsNone(r["m2"]["first_ctx"])
        self.assertIsNone(r["s1"]["first_ctx"])
        st = tokens.stats(list(r.values()))
        self.assertEqual(st["first_ctx_p90"], 1_000_000)

    def test_since_filter(self):
        self.assertEqual(sorted(self.recs("24h")), ["m1", "m2", "m9", "s1"])
        self.assertEqual(sorted(self.recs("7d")), ["b1", "m1", "m2", "m9", "s1"])

    def test_summarize(self):
        rows = {x["group"]: x for x in tokens.summarize(list(self.recs().values()), "role")}
        self.assertEqual(rows["Developer"]["sessions"], 1)
        self.assertEqual(rows["Developer"]["input"], 100 + 5000 + 1_000_000)
        self.assertEqual(rows["unknown"]["sessions"], 1)
        models = {x["group"] for x in tokens.summarize(list(self.recs().values()), "model")}
        self.assertEqual(models, {"claude-opus-5-5", "claude-haiku-4-5", "claude-sonnet-4-5", "<synthetic>"})
        st = tokens.stats(list(self.recs("24h").values()))
        self.assertAlmostEqual(st["subagent_share"], 1.0 / st["usd"], places=3)

    def test_daily_line(self):
        cfg = {"claude": {"config_dir": str(self.proj.parent.parent)}}
        line = tokens.daily_line(self.root, cfg, "24h")
        usd = 0.0254 + 0.2 + 1.0
        self.assertRegex(line, r"^\d{4}-\d\d-\d\d 24h: ")
        self.assertIn(f"${usd:.2f} est · 1 sessions · no merges", line)
        self.state.mkdir(exist_ok=True)
        with (self.state / "events.jsonl").open("w") as fh:
            for k in ("merged", "merged", "gate_failed"):
                fh.write(json.dumps({"ts": ts(1), "kind": k, "tickets": ["T-12"]}) + "\n")
            fh.write(json.dumps({"ts": ts(48), "kind": "merged"}) + "\n")
        line = tokens.daily_line(self.root, cfg, "24h")
        self.assertTrue(line.endswith(f"· 2 merges · ${usd / 2:.2f}/merge"), line)

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["tokens", *argv])
        return code, out.getvalue()

    def test_cli(self):
        code, out = self.run_cli("--since", "7d", "--by", "ticket", "--dir", str(self.proj))
        self.assertEqual(code, 0)
        self.assertIn("T-12", out)
        self.assertIn("ACME-7", out)
        self.assertIn("estimates", out)
        code, out = self.run_cli("--json", "--dir", str(self.proj))
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["summary"]["sessions"], 1)
        code, out = self.run_cli("line", "--dir", str(self.proj))
        self.assertEqual(code, 0)
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertIn("no merges", out)
        code, out = self.run_cli("--since", "yesterday-ish", "--dir", str(self.proj))
        self.assertEqual(code, 2)

    def test_old_lines_are_skipped_undecoded_and_each_sessions_first_reply_stays(self):
        import datetime as dt
        z = lambda h: (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%S.000Z")  # noqa: E731
        f = self.proj / "long.jsonl"
        rows = [user("l", "acme-app Developer · T-77 go", z(90)), asst("l", "o1", "claude-opus-5-5", z(90), i=7),
                *(asst("l", f"o{n}", "claude-opus-5-5", z(80), i=1) for n in range(2, 9)),
                asst("other", "x1", "claude-opus-5-5", z(80), i=9),          # the first of another session: kept
                asst("l", "new", "claude-opus-5-5", z(1), i=5), asst("other", "x2", "claude-opus-5-5", z(1), i=5)]
        f.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
        real, seen = json.loads, []
        tokens._FILES.clear()
        with mock.patch.dict(tokens._KEEP, sec=0.0), \
                mock.patch.object(tokens.json, "loads", side_effect=lambda s: seen.append(s) or real(s)):
            got = [r for r in tokens.scan([self.proj], since="24h") if r["session"] in ("l", "other")]
        self.assertEqual([(r["id"], r["first_ctx"]) for r in got], [("new", None), ("x2", None)])
        self.assertEqual({r["ticket"] for r in got if r["session"] == "l"}, {"T-77"})
        self.assertFalse([s for s in seen if '"o5"' in s])

    def test_a_second_copy_of_a_chat_is_not_read_and_changes_nothing(self):
        a, b = self.proj / "moved.jsonl", self.proj / "old" / "moved.jsonl"
        rows = [user("m", "acme-app Developer · T-9 go", ts(3))] + [
            asst("m", f"c{n}", "claude-opus-5-5", ts(2), i=n) for n in range(60)]
        write(a, rows)
        write(b, rows[:40])
        write(self.proj / "third" / "moved.jsonl", [user("n", "another chat of that name", ts(3))] + rows[1:40])
        whole = tokens.scan([self.proj], since="24h")
        tokens._FILES.clear()
        with mock.patch.object(tokens, "COPY_MIN", 1):
            self.assertEqual(tokens._copies([a, b, self.proj / "third" / "moved.jsonl"], None), {b})
            self.assertEqual(tokens.scan([self.proj], since="24h"), whole)

    def test_transcript_dirs_prefix(self):
        nested = self.proj.parent / (tokens.slug(self.root) + "--worktrees-t1")
        nested.mkdir()
        (self.proj.parent / "other-project").mkdir()
        dirs = tokens.transcript_dirs(self.root, {"claude": {"config_dir": str(self.proj.parent.parent)}})
        self.assertEqual(sorted(dirs), sorted([self.proj, nested]))


if __name__ == "__main__":
    unittest.main()
