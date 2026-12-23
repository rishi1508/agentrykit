"""Web v2: the page built from the approved mockup (docs/design/web-v2), served at `/?v=2` since web v3."""
import http.client
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_web import TOKEN, WebBase  # noqa: F401

from agentrykit import web

V2 = (Path(web.__file__).parent / "templates" / "web_page_v2.html").read_text()
CSS = V2.split("<style", 1)[1].split("</style>", 1)[0]
SCRIPT = V2.split("<script", 1)[1].split("</script>", 1)[0]


def tokens(block: str) -> dict[str, str]:
    return dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", block))


def rule(selector: str) -> str:
    i = re.search(re.escape(selector) + r"\s*\{", CSS).end()
    return CSS[i:CSS.index("}", i)]


class ServedTest(WebBase):
    def get(self, path: str):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path, headers={"Host": f"127.0.0.1:{self.port}"})
        r = c.getresponse()
        body = r.read().decode()
        c.close()
        return r, body

    def test_v2_and_the_classic_page_stay_behind_a_flag(self):
        r, body = self.get("/?v=2")
        self.assertEqual(r.status, 200)
        self.assertIn("<title>AgentryKit Home</title>", body)
        self.assertIn('id="page"', body)
        r, classic = self.get("/?classic=1")
        self.assertEqual(r.status, 200)
        self.assertNotIn('id="page"', classic)
        self.assertIn("X-AK-Token", classic)
        self.assertNotEqual(body, classic)

    def test_both_pages_keep_the_strict_policy(self):
        for path in ("/?v=2", "/?classic=1"):
            r, body = self.get(path)
            csp = r.getheader("Content-Security-Policy", "")
            nonce = re.search(r"script-src 'nonce-([A-Za-z0-9_-]{16,})'", csp).group(1)
            self.assertIn(f'<script nonce="{nonce}">', body, path)
            self.assertNotIn("__NONCE__", body, path)
            self.assertNotRegex(body, r"\son[a-z]+=", path)
            self.assertNotRegex(body, r"\sstyle=", path)
            self.assertNotIn("unsafe-inline", csp)

    def test_agent_text_reaches_the_page_as_plain_text(self):
        a = self.boards["acme-app"]
        t = a.add("developer", "<script>alert(1)</script>\x1b[31mred\x07")["id"]
        a.update(t, status="blocked", note='<img src=x onerror=alert(1)> which port?', ask_owner=True)
        st, q = self.req("GET", "/api/queue")
        self.assertEqual(st, 200)
        it = next(i for i in q if i["ticket"] == t)
        self.assertNotIn("\x1b", it["title"])
        self.assertNotIn("\x07", it["title"])
        # the server keeps it as text; the page escapes it before it becomes markup
        self.assertIn("esc(it.title)", SCRIPT)
        self.assertIn("esc(it.ask", SCRIPT)

    def test_the_board_says_how_many_tickets_a_column_holds(self):
        b = self.boards["acme-app"]
        for n in range(3):
            b.update(b.add("developer", f"t{n}")["id"], status="done")
        st, board = self.req("GET", "/api/board/" + self.key("acme-app"))
        self.assertEqual(st, 200)
        done = next(c for c in board["columns"] if c["status"] == "done")
        self.assertEqual(done["total"], 3)
        self.assertLessEqual(len(done["cards"]), done["total"])


class TokensTest(unittest.TestCase):
    def test_light_and_dark_define_the_same_tokens(self):
        light = tokens(rule(":root"))
        dark = tokens(rule(':root[data-theme="dark"]'))
        colours = {k for k, v in light.items() if v.strip().startswith(("#", "rgb", "hsl", "oklch", "color-mix"))}
        self.assertGreater(len(colours), 15)
        self.assertEqual(colours - set(dark), set(), "a colour token has no dark value")
        self.assertNotEqual(light["--bg"], dark["--bg"])
        self.assertNotEqual(light["--text"], dark["--text"])

    def test_the_phone_setting_picks_dark_when_nothing_was_chosen(self):
        m = re.search(r"@media \(prefers-color-scheme: ?dark\)\s*\{\s*:root:not\(\[data-theme=\"light\"\]\)\s*\{([^}]*)\}", CSS)
        self.assertIsNotNone(m)
        self.assertEqual(tokens(m.group(1)).get("--bg"), tokens(rule(':root[data-theme="dark"]'))["--bg"])

    def test_motion_stops_when_the_phone_asks(self):
        self.assertIn("prefers-reduced-motion", CSS)


class ScriptTest(unittest.TestCase):
    def test_every_value_in_the_page_script_is_escaped(self):
        # Each ${...} is esc()/num(), a function that returns markup it escaped, a fixed word from this script,
        # a boolean, or a CSS.escape() inside a selector. Anything else (a raw value) fails.
        safe = re.compile(
            r"^(esc|num|ic|av|pc|plural|card|composer|undoRow|queueHtml|proof|project|missingRow|working|doneRow|hero|skeleton|seg|leg|head|CSS\.escape)\("
            r"|^(dis|chip|acts|cls|k|state|cl|word|l|html|c|p|what)$"                     # fixed markup or words built in this script
            r"|^(S\.tab === k|notifyOn\(\)|S\.codes)$"                           # booleans
            r"|^(ev|S\.projects\.map\(project\)|here\.map\(project\))\.join\(\"\"\)$|^S\.projects\.map\(project\)\.join"
            r"|^(rows|f)\.map\(\(\w+\) => `"                                      # templates whose own ${} are checked too
            r"|^[\w.!()&|\s=\"'<>\[\]]+\?\s*[`'\"\w(]")                          # cond ? `markup` : ...
        bad = [m for m in re.findall(r"\$\{([^}]*)\}", SCRIPT) if not safe.search(m.strip())]
        self.assertEqual(bad, [])
        self.assertNotIn(".innerHTML = it.", SCRIPT)
        self.assertNotIn("innerHTML = e.", SCRIPT)

    def test_answers_wait_five_seconds_each_on_their_own_timer(self):
        self.assertIn("const UNDO_MS = 5000", SCRIPT)
        self.assertIn("p.h = setTimeout(() => send(p), UNDO_MS)", SCRIPT)
        self.assertIn('addEventListener("pagehide", () => flush(true))', SCRIPT)
        self.assertIn("if (isStale()) return toast(", SCRIPT)

    def test_a_project_with_a_ticket_in_review_is_not_all_done(self):
        self.assertIn("(Number(p.review) || 0) + (Number(p.blocked) || 0) - need", SCRIPT)
        self.assertIn("Math.max(0, busy)", SCRIPT)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_the_script_parses(self):
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(SCRIPT.split(">", 1)[1])
        r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
        Path(f.name).unlink()
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
