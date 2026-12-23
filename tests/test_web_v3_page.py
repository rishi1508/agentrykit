"""Web v3: the Jira-style page from the approved mockup (docs/design/web-v3), served at `/` and at
its own paths. v2 stays at `/?v=2` and the classic page at `/?classic=1`."""
import http.client
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_web import WebBase

from agentrykit import web

V3 = (Path(web.__file__).parent / "templates" / "web_page_v3.html").read_text()
CSS = V3.split("<style", 1)[1].split("</style>", 1)[0]
SCRIPT = V3.split("<script", 1)[1].split("</script>", 1)[0].split(">", 1)[1]


def tokens(block: str) -> dict[str, str]:
    return dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", block))


def rule(selector: str) -> str:
    i = re.search(re.escape(selector) + r"\s*\{", CSS).end()
    return CSS[i:CSS.index("}", i)]


def interpolations(js: str) -> list[str]:
    """Every ${...} in the script, nested ones included."""
    out, i = [], 0
    while (i := js.find("${", i)) >= 0:
        depth, j = 0, i + 2
        while not (js[j] == "}" and depth == 0):
            depth += {"{": 1, "}": -1}.get(js[j], 0)
            j += 1
        out.append(js[i + 2:j].strip())
        i += 2
    return out


class ServedTest(WebBase):
    def get(self, path: str):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path, headers={"Host": f"127.0.0.1:{self.port}"})
        r = c.getresponse()
        body = r.read().decode()
        c.close()
        return r, body

    def test_every_page_path_serves_v3(self):
        for path in ("/", "/index.html", "/all", "/all/list", "/needs", "/p/acme-app", "/p/acme-app/list",
                     "/t/acme-app/T-12", "/all/list?status=review&pri=P0,P1&q=port"):
            r, body = self.get(path)
            self.assertEqual(r.status, 200, path)
            self.assertIn('id="side"', body, path)
            self.assertIn("<title>AgentryKit</title>", body, path)

    def test_the_old_pages_stay_behind_their_flags(self):
        _, v3 = self.get("/")
        _, v2 = self.get("/?v=2")
        _, classic = self.get("/?classic=1")
        self.assertIn('id="page"', v2)
        self.assertNotIn('id="side"', v2)
        self.assertNotIn('id="page"', classic)
        self.assertEqual(len({v3, v2, classic}), 3)

    def test_unknown_paths_are_not_found(self):
        for path in ("/p", "/p/acme-app/board", "/t/acme-app", "/t/acme-app/12", "/t/acme-app/T-1/x", "/all/x",
                     "/needs/x", "/p/%2e%2e", "/p/-x", "/nope", "/all/list/x"):
            r, _ = self.get(path)
            self.assertEqual(r.status, 404, path)

    def test_the_page_keeps_the_strict_policy(self):
        for path in ("/", "/all/list", "/t/acme-app/T-1"):
            r, body = self.get(path)
            csp = r.getheader("Content-Security-Policy", "")
            nonce = re.search(r"script-src 'nonce-([A-Za-z0-9_-]{16,})'", csp).group(1)
            self.assertIn(f"style-src 'nonce-{nonce}'", csp)
            self.assertIn(f'<script nonce="{nonce}">', body)
            self.assertIn(f'<style nonce="{nonce}">', body)
            self.assertNotIn("__NONCE__", body)
            self.assertNotIn("unsafe-inline", csp)
            self.assertIn("default-src 'none'", csp)
            self.assertIn("connect-src 'self'", csp)

    def test_the_page_needs_the_right_host(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/all", headers={"Host": "evil.example"})
        self.assertNotEqual(c.getresponse().status, 200)
        c.close()


class MarkupTest(unittest.TestCase):
    def test_no_inline_style_or_handlers(self):
        self.assertNotRegex(V3, r"\son[a-z]+=")
        self.assertNotRegex(V3, r"\sstyle=")

    def test_every_value_in_the_page_script_is_escaped(self):
        # A ${...} that is only a name (no call, no operator) must be one this script built itself; agent text
        # (titles, asks, owners, names, scope) reaches markup only through esc() or a helper that calls it.
        built_here = {"S.drawer", "S.sel", "exp", "open", "dx", "dy", "tag", "views", "msg", "c",
                      "D.x - D.ox", "D.y - D.oy", "gb.left - b.left", "gb.top - b.top", "opts.from.x - b.left",
                      "opts.from.y - b.top", "i === sOn", "sc", "tab === k", "ask", "desc", "close", "pic", 'S.open === "menu"', 'r.view === "board"', 'r.view === "list"'}
        bare = [e for e in interpolations(SCRIPT) if re.fullmatch(r"[\w.!\s=\"<>+-]+", e) and e not in built_here]
        self.assertEqual(bare, [])
        agent = r"(title|ask|owner|role|who|scope|summary|name|details|text)"
        self.assertNotRegex(SCRIPT, r"\$\{\s*[\w.]+\." + agent + r"\s*\}")
        self.assertNotRegex(SCRIPT, r">[`'\"]\s*\+\s*[\w.]+\." + agent + r"\b")      # "<b>" + t.title
        self.assertIn("esc(t.title)", SCRIPT)
        self.assertIn("esc(it.ask)", SCRIPT)
        self.assertNotIn("innerHTML = e.", SCRIPT)

    def test_ticket_ids_never_wrap(self):
        self.assertRegex(rule(".card .ft .key"), r"white-space:\s*nowrap")

    def test_light_and_dark_define_the_same_tokens(self):
        light = tokens(rule(":root"))
        dark = tokens(rule(':root[data-theme="dark"]'))
        colours = {k for k, v in light.items() if v.strip().startswith(("#", "rgb", "hsl", "oklch", "color-mix"))}
        self.assertGreater(len(colours), 15)
        self.assertEqual(colours - set(dark), set(), "a colour token has no dark value")
        m = re.search(r"@media \(prefers-color-scheme: ?dark\)\s*\{\s*:root:not\(\[data-theme=\"light\"\]\)\s*\{([^}]*)\}", CSS)
        self.assertIsNotNone(m)
        self.assertEqual(tokens(m.group(1)).get("--bg"), dark["--bg"])

    def test_motion_is_transform_and_opacity_only(self):
        for m in re.finditer(r"transition:\s*([^;]+);", CSS):
            props = [p.strip().split()[0] for p in m.group(1).split(",")]
            self.assertTrue(set(props) <= {"transform", "opacity", "none", "background", "border-color", "color",
                                           "box-shadow", "background-color", "outline-color"}, m.group(0))
        for frames in re.findall(r"\.animate\(\s*\w*,?\s*(\[[^\]]*\])", SCRIPT):
            for prop in re.findall(r"\{\s*(\w+):", frames):
                self.assertIn(prop, {"transform", "opacity"}, frames)
        for body in re.findall(r"@keyframes [\w-]+\s*\{((?:[^{}]*\{[^}]*\})*)", CSS):
            for prop in re.findall(r"([\w-]+)\s*:", body):
                self.assertIn(prop, {"transform", "opacity"}, body)

    def test_reduced_motion_is_still_frames(self):
        self.assertIn("prefers-reduced-motion", CSS)
        self.assertIn('matchMedia("(prefers-reduced-motion: reduce)")', SCRIPT)
        self.assertIn("still.matches ||", SCRIPT)

    def test_durations_are_time_and_drag_runs_per_frame(self):
        self.assertIn("requestAnimationFrame(frame)", SCRIPT)
        self.assertNotRegex(SCRIPT, r"frame\s*(\+\+|\+= 1)")       # no frame counting: a 144 Hz screen is not faster
        self.assertIn(".cards > .card:nth-child(n+13) { content-visibility: auto;", CSS)  # a long column's tail renders on scroll
        self.assertNotIn(".card { transition: transform var(--dur-micro) var(--ease-out); content-visibility", CSS)  # first screen painted up front
        self.assertIn("body:not(.dragging) .card:hover", CSS)   # no hover lift/shadow raster under a drag
        self.assertIn(".board { will-change: scroll-position;", CSS)

    def test_answers_by_drag_wait_five_seconds_with_undo(self):
        self.assertIn("const UNDO_MS = 5000", SCRIPT)
        self.assertIn("p.h = setTimeout(() => send(p), UNDO_MS)", SCRIPT)
        self.assertIn('addEventListener("pagehide", () => flush(true))', SCRIPT)
        self.assertIn('if (isStale()) { toast("Not connected. Answers are paused."); return false; }', SCRIPT)
        # only the owner's own answers: approve from review, send back from review or blocked
        self.assertIn('const DROPS = {review: {done: "approve", queued: "reject", "in-progress": "reject"}, '
                      'blocked: {queued: "reject", "in-progress": "reject"}};', SCRIPT)
        self.assertIn("const canDrag = (t) => t.needs_owner && !t.answered && !!DROPS[t.status] && !isStale();", SCRIPT)

    def test_a_drop_or_undo_redraws_only_its_two_columns(self):
        # a full draw() rebuilt #main and read every card's rect: 23-37 ms on drop, past the ~6.9 ms frame budget
        body = lambda name: SCRIPT.split("function " + name + "(", 1)[1].split("\nfunction ", 1)[0]
        for name in ("holdAnswer", "undo"):     # hold() (the drag) hands its answer to holdAnswer()
            self.assertIn("shift([...new Set([", body(name))
            self.assertNotRegex(body(name), r"\bdraw\(")
        self.assertIn("S.drawn.main = null;", body("shift"))      # the next refresh rebuilds the whole page
        self.assertIn("column(r, cols, k, l, showProj, i)", body("board"))   # one markup for both paths

    def test_folds_and_theme_stay_in_this_browser(self):
        self.assertIn('pref("ak-tree", JSON.stringify(S.tree))', SCRIPT)
        self.assertIn('pref("ak-theme", t)', SCRIPT)

    def test_narrow_screens_keep_hidden_things_hidden(self):
        # the drawer scrim is [hidden] until the drawer opens; a bare `.only-drawer {display: … !important}` came later
        # in the sheet and covered every phone frame. A hidden breadcrumb level takes its "/" too.
        self.assertNotRegex(V3, r"\.only-drawer \{ display: flex")
        self.assertIn(".only-drawer:not([hidden]) { display: flex !important; }", V3)
        self.assertIn(".crumbs .mid, .crumbs .mid + .sep { display: none; }", V3)

    def test_only_what_is_in_front_takes_focus(self):
        # a closed drawer sits off screen under 1024 px and must not take Tab; an open drawer or dialog
        # makes the rest inert, so focus stays inside it, moves in on open and back to the menu button on close.
        body = SCRIPT.split("function modal(", 1)[1].split("\nfunction ", 1)[0]
        self.assertIn('$("side").inert = (narrow.matches && !S.drawer) || !!S.layer;', body)
        self.assertIn('for (const id of ["top", "bnr", "main", "menuL", "abarL"]) $(id).inert = front;', body)
        self.assertIn("#side .dhead [data-act=drawer]", body)
        self.assertIn("#top [data-act=drawer]", body)
        self.assertIn("  modal();\n", SCRIPT.split("function draw(", 1)[1].split("\nfunction ", 1)[0])

    def test_search_is_a_combobox_with_its_own_listbox(self):
        # axe: aria-expanded is not allowed on a plain search box, and a listbox holds only options
        self.assertIn('id="q" type="search" role="combobox" aria-autocomplete="list"', V3)
        self.assertIn('aria-controls="sopts"', V3)
        self.assertIn('<div id="sopts" role="listbox" aria-labelledby="sresT">', SCRIPT)
        self.assertIn('q.setAttribute("aria-activedescendant", "sopt-" + sOn)', SCRIPT)
        self.assertNotIn("aria-pressed", V3)            # a filter link marks itself with aria-current, not a button state
        self.assertNotRegex(V3, r"<dl[^>]*>\s*<h3")     # a definition list holds only dt/dd

    def test_no_answer_on_first_load_is_not_a_missing_page(self):
        self.assertIn('else if (S.phase === "offline-first") main = cannotReach();', SCRIPT)
        self.assertIn("<h2>Can't reach AgentryKit</h2>", SCRIPT)
        self.assertIn('data-act="retry">Try again', SCRIPT.split("function cannotReach(", 1)[1].split("\nfunction ", 1)[0])

    def test_a_refresh_swaps_only_what_changed(self):
        # At 144 Hz a poll that rebuilt all of #main cost ~40 ms (6 dropped frames); a refresh of the same
        # board or list now swaps only the changed nodes, and nothing on an answer path forces a layout.
        self.assertIn('patch("main", main) : put("main", main)', SCRIPT)
        self.assertIn("n.isEqualNode(m)", SCRIPT.split("function sync(", 1)[1].split("\nfunction ", 1)[0])
        self.assertNotIn("offsetWidth", SCRIPT)
        end = SCRIPT.split("function endDrag(", 1)[1].split("\nfunction ", 1)[0]
        self.assertLess(end.index("getBoundingClientRect"), end.index("classList.remove"))   # read before write

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_the_script_parses(self):
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(SCRIPT)
        r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
        Path(f.name).unlink()
        self.assertEqual(r.returncode, 0, r.stderr)


ANSWERS_HARNESS = r"""
let clock = 0, timers = [], posts = [], toasts = [], focused = 0, composed = [];
const setTimeout = (f, ms) => { const h = {f, at: clock + ms}; timers.push(h); return h; };
const clearTimeout = (h) => { timers = timers.filter((x) => x !== h); };
const advance = (ms) => { clock += ms; for (const h of timers.filter((x) => x.at <= clock)) { clearTimeout(h); h.f(); } };
const Date = {now: () => clock};
const UNDO_MS = 5000;
const S = {held: [], moved: {}, compose: null, ticket: null};
const held = (k, id) => S.held.find((p) => p.key === k && p.ticket === id);
const isStale = () => false;
const draw = () => {}, refresh = () => {}, shift = () => {}, colOf = (s) => s;
const toast = (t) => toasts.push(t);
const api = (path, body) => { posts.push({path, body}); return Promise.resolve({}); };
const focusApprove = () => { focused++; };
const openCompose = (v) => { composed.push(v); };
__BLOCK__
const review = {key: "atlas", ticket: "T-41", title: "Rest timer", status: "review", needs_owner: true};
const blocked = {key: "atlas-console", ticket: "T-7", title: "Gym CSV", status: "blocked", needs_owner: true};
const out = {};
const run = (name, t, verb, text) => { posts = []; S.held = []; S.moved = {}; const ok = answer(t, verb, text); advance(10000); out[name] = {ok, posts: posts.map((p) => p.body), path: posts.map((p) => p.path)}; };
run("approve", review, "approve");
run("changes", review, "changes", " Make the chime louder ");
run("question", review, "question", "Which phones?");
run("reply", blocked, "reply", "Use the CSV from Drive");
run("back", blocked, "back", "Ask the gym first");
run("changes_empty", review, "changes", "  ");
run("wrong_verb", blocked, "approve");
posts = []; S.held = []; answer(review, "approve"); advance(4000); undo(); advance(10000); out.undo = posts.length;
posts = []; S.held = []; out.keyA = ticketKey("a", review); advance(10000); out.keyA_posts = posts.length; out.focused = focused;
out.keyR = ticketKey("r", review); out.keyX = ticketKey("x", blocked); out.composed = composed;
posts = []; S.held = []; answer(review, "approve"); flush(true); out.leave = posts.length;
console.log(JSON.stringify(out));
"""


class AnswerFlowTest(unittest.TestCase):
    """The answer logic itself, run under node: each verdict posts the right /api/decide body after the 5 s hold,
    Undo sends nothing, A only moves focus, and leaving the page sends what was held."""

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_answers(self):
        import json
        block = SCRIPT.split("/* answers:begin", 1)[1].split("*/", 1)[1].split("/* answers:end */", 1)[0]
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(ANSWERS_HARNESS.replace("__BLOCK__", block))
        r = subprocess.run(["node", f.name], capture_output=True, text=True)
        Path(f.name).unlink()
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        body = lambda p, t, v, x="": [{"project": p, "ticket": t, "verdict": v, "text": x}]
        self.assertEqual(out["approve"]["posts"], body("atlas", "T-41", "approve"))
        self.assertEqual(out["approve"]["path"], ["/api/decide"])
        self.assertEqual(out["changes"]["posts"], body("atlas", "T-41", "reject", "Make the chime louder"))
        self.assertEqual(out["question"]["posts"], body("atlas", "T-41", "reply", "Which phones?"))
        self.assertEqual(out["reply"]["posts"], body("atlas-console", "T-7", "reply", "Use the CSV from Drive"))
        self.assertEqual(out["back"]["posts"], body("atlas-console", "T-7", "reject", "Ask the gym first"))
        for name in ("changes_empty", "wrong_verb"):          # nothing to say, or not an answer this ticket takes
            self.assertEqual((out[name]["ok"], out[name]["posts"]), (False, []), name)
        self.assertEqual(out["undo"], 0)
        self.assertEqual((out["keyA"], out["keyA_posts"], out["focused"]), (True, 0, 1))
        self.assertEqual(out["composed"], ["question", "back"])
        self.assertEqual(out["leave"], 1)


class FaviconTest(WebBase):
    def test_the_tab_icon_is_served(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/favicon.svg", headers={"Host": f"127.0.0.1:{self.port}"})
        r = c.getresponse()
        body = r.read().decode()
        c.close()
        self.assertEqual(r.status, 200)
        self.assertTrue(r.getheader("Content-Type", "").startswith("image/svg+xml"))
        self.assertIn("<svg", body)
        self.assertIn('<link rel="icon" href="/favicon.svg"', V3)


if __name__ == "__main__":
    unittest.main()
