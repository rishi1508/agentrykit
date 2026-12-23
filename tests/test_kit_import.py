"""ak roles import / ak rules import / ak import caps, the doctor's view of imported briefs, the cockpit keys."""
import io
import json
import unittest
from pathlib import Path

from agentrykit import boardpane as P
from agentrykit import config as C
from agentrykit import doctor as D
from agentrykit import kit_import as K
from agentrykit import roles as R

from test_roles import project, run

CFG = """
[project]
name = "acme-app"
owner = "Sam"
[roles.assistant]
kind = "solo"
[roles.lead]
kind = "solo"
[roles.developer]
cap = 2
"""

AGENT = """---
name: acme-{role}
description: Acme {role}
model: sonnet
effort: high
---

You are an Acme {role}.
"""

LEARNED = "# Brief\n\nRule one.\n\n## Learned\n- (Dev 1) lesson with `code` and \\escapes kept\n"


def sources(d: Path) -> Path:
    src = d / "src"
    (src / "agents").mkdir(parents=True)
    (src / "briefs").mkdir()
    for role in ("developer", "manager", "dev"):
        (src / "agents" / f"acme-{role}.md").write_text(AGENT.format(role=role))
    (src / "briefs" / "developer.md").write_text(LEARNED)
    (src / "briefs" / "manager.md").write_text("Manager brief, no newline at end")
    return src


class RolesImport(unittest.TestCase):
    def test_import_keeps_text_verbatim_maps_manager_and_creates_custom(self):
        with project(CFG) as root:
            src = sources(root.parent)
            code, out = run("roles", "import", str(src / "agents"), str(src / "briefs"))
            self.assertEqual(code, 0, out)
            dev = R.project_role_path(root, "developer").read_text()
            self.assertTrue(dev.startswith("\nYou are an Acme developer.\n"))
            self.assertIn(LEARNED, dev)                    # '## Learned' kept byte for byte
            self.assertTrue(R.project_role_path(root, "lead").is_file())      # manager -> lead
            self.assertFalse(R.project_role_path(root, "manager").exists())
            self.assertTrue(R.project_role_path(root, "dev").is_file())       # unknown name -> custom role
            cfg = R.load_config(root)
            self.assertIn("dev", cfg["roles"])
            self.assertEqual(cfg["roles"]["developer"]["model"], "sonnet")
            self.assertEqual(cfg["roles"]["dev"]["effort"], "high")
            self.assertIn("Rule one.", R.render_role(root, "developer"))
            for row in K.verify_roles(root):
                self.assertTrue(row["in_project"] and row["source_equal"], row)
            m = K.imported_roles(root)["developer"]["parts"]
            self.assertEqual(m[1]["sha256"], K.sha(LEARNED))
            self.assertTrue((root / ".agentrykit/import/roles-report.json").is_file())

    def test_dry_run_writes_nothing_and_rerun_is_unchanged(self):
        with project(CFG) as root:
            src = sources(root.parent)
            before = (root / ".agentrykit/config.toml").read_text()
            r = K.import_roles(root, [str(src / "agents"), str(src / "briefs")], dry_run=True)
            self.assertEqual({x["action"] for x in r["roles"]}, {"create"})
            self.assertFalse((root / ".agentrykit/roles").exists())
            self.assertEqual((root / ".agentrykit/config.toml").read_text(), before)
            K.import_roles(root, [str(src / "agents"), str(src / "briefs")])
            again = K.import_roles(root, [str(src / "agents"), str(src / "briefs")])
            self.assertEqual({x["action"] for x in again["roles"]}, {"unchanged"})

    def test_hand_made_override_kept_unless_force_but_shipped_copy_replaced(self):
        with project(CFG) as root:
            src = sources(root.parent)
            R.install(root, ["lead"])                       # what `ak init` writes: replaceable
            mine = R.project_role_path(root, "developer")
            mine.parent.mkdir(parents=True, exist_ok=True)
            mine.write_text("my own developer text\n")
            r = K.import_roles(root, [str(src / "agents"), str(src / "briefs")])
            acts = {x["role"]: x["action"] for x in r["roles"]}
            self.assertEqual(acts["lead"], "replace")
            self.assertTrue(acts["developer"].startswith("kept"))
            self.assertEqual(mine.read_text(), "my own developer text\n")
            K.import_roles(root, [str(src / "agents"), str(src / "briefs")], force=True)
            self.assertIn(LEARNED, mine.read_text())

    def test_bad_model_is_listed_not_dropped(self):
        with project(CFG) as root:
            src = sources(root.parent)
            (src / "agents" / "acme-dev.md").write_text(AGENT.format(role="dev").replace("sonnet", "gpt-9"))
            r = K.import_roles(root, [str(src / "agents")])
            self.assertEqual([x["key"] for x in r["rejected"]], ["roles.dev.model"])
            code, out = run("roles", "import", str(src / "agents"))
            self.assertEqual(code, 1)
            self.assertIn("REJECTED roles.dev.model", out)

    def test_doctor_never_fails_an_imported_brief_and_limit_is_configurable(self):
        with project(CFG) as root:
            src = sources(root.parent)
            (src / "briefs" / "developer.md").write_text(LEARNED + "word " * 20000)
            K.import_roles(root, [str(src / "agents"), str(src / "briefs")])
            self.assertEqual(_status(root), "ok")              # 20k words, imported: no limit by default
            C.set_key(root, "budget.imported_brief_tokens_max", "5000")
            self.assertEqual(_status(root), "warn")            # over the set limit: a warning, never a failure
            R.project_role_path(root, "developer").write_text("edited by hand " * 4000)   # no longer the import
            self.assertEqual(_status(root), "fail")


def _status(root, name="developer"):
    d = D.Doctor(root, C.load(root))
    d.check_sizes()
    return next(c.status for c in d.checks if c.name == f"role {name}")


class RulesImport(unittest.TestCase):
    def test_rules_verbatim_pointer_and_idempotent(self):
        with project(CFG) as root:
            (root / ".agentrykit/rules.md").write_text("# Rules\n1. Be kind.\n")
            src = root.parent / "PINNED.md"
            src.write_text("# Pinned\nP1 keep it\n\n## P2\ntext\n")
            code, out = run("rules", "import", str(src), "--dry-run")
            self.assertEqual(code, 0, out)
            self.assertFalse((root / ".agentrykit/rules").exists())
            run("rules", "import", str(src))
            self.assertEqual((root / ".agentrykit/rules/pinned.md").read_text(), src.read_text())
            rules_md = (root / ".agentrykit/rules.md").read_text()
            self.assertTrue(rules_md.startswith("# Rules\n1. Be kind.\n"))
            self.assertIn("- .agentrykit/rules/pinned.md", rules_md)
            r = K.import_rules(root, [str(src)])
            self.assertEqual(r["files"][0]["action"], "unchanged")
            self.assertEqual(r["rules_md"], "unchanged")
            self.assertEqual(K.verify_rules(root), [{"name": "pinned", "in_project": True, "source_equal": True}])
            code, out = run("rules", "show", "pinned")
            self.assertIn("P1 keep it", out)


class CapsImport(unittest.TestCase):
    CAPS = ("# header comment\n"
            "developer=4   # why: busy night\n"
            "manager=1\n"
            "mem_min_gb=10  # floor\n"
            "heavy_slots=2\n"
            "heavy_limit_browser=45\n"
            "heavy_limit_other=80\n"
            "heavy_browser_max=2\n"
            "gate_max_hold_min=70\n"
            "renderer_guard_gb=6   # engine thing\n"
            "qa=abc\n"
            "not a pair\n")

    def test_maps_lists_engine_owned_and_rejects(self):
        with project(CFG) as root:
            f = root.parent / "caps"
            f.write_text(self.CAPS)
            r = K.import_caps(root, str(f), dry_run=True)
            self.assertEqual(C.load(root).get("limits.heavy_slots"), C.SCHEMA["limits.heavy_slots"].default)
            mapped = {x["key"]: x["setting"] for x in r["mapped"]}
            self.assertEqual(mapped["developer"], "roles.developer.cap")
            self.assertEqual(mapped["manager"], "roles.lead.cap")
            self.assertEqual(mapped["mem_min_gb"], "limits.mem_floor_gb")
            self.assertEqual(mapped["heavy_limit_browser"], "limits.browser_max_hold_min")
            self.assertEqual(mapped["heavy_limit_other"], "limits.heavy_max_hold_min")
            self.assertEqual(mapped["heavy_browser_max"], "limits.browser_slots")
            self.assertEqual(mapped["gate_max_hold_min"], "limits.gate_max_hold_min")
            self.assertEqual([x["key"] for x in r["engine_owned"]], ["renderer_guard_gb"])
            self.assertEqual(r["engine_owned"][0]["comment"], "engine thing")
            self.assertEqual([x["key"] for x in r["rejected"]], ["qa"])    # qa not enabled here
            self.assertEqual(len(r["unparsed"]), 1)
            code, out = run("import", "caps", str(f))
            self.assertEqual(code, 1, out)                 # something was rejected: say so in the exit code
            cfg = C.load(root)
            self.assertEqual(cfg.get("limits.heavy_slots"), 2)
            self.assertEqual(cfg.get("limits.mem_floor_gb"), 10.0)
            self.assertEqual(cfg.roles()["developer"]["cap"], 4)
            self.assertEqual(cfg.roles()["lead"]["cap"], 1)
            rep = json.loads((root / ".agentrykit/import/caps-report.json").read_text())
            self.assertEqual(rep["source_sha256"], K.sha(self.CAPS))
            self.assertIn("engine-owned", out)

    def test_map_option_and_bad_value(self):
        with project(CFG) as root:
            f = root.parent / "caps"
            f.write_text("heavy_slots=0\nchats_x=5\nheavy_slots_x=1\n")
            r = K.import_caps(root, str(f), mapping=["chats_x=limits.max_chats", "heavy_slots_x=engine"])
            self.assertEqual([x["key"] for x in r["rejected"]], ["heavy_slots"])     # min 1: refused, listed
            self.assertEqual([x["key"] for x in r["mapped"]], ["chats_x"])
            self.assertEqual([x["key"] for x in r["engine_owned"]], ["heavy_slots_x"])
            self.assertEqual(C.load(root).get("limits.max_chats"), 5)


class Cockpit(unittest.TestCase):
    def test_L_shows_rules_and_M_runs_the_import_entry(self):
        v = P.View(lambda: [], size=lambda: (40, 10), rules=lambda: "# Rules\n" + "\n".join(f"P{i}" for i in range(30)))
        self.assertIsNone(v.key("L"))
        lines = v.lines()
        self.assertEqual(lines[0], "# Rules")
        v.key("j")
        self.assertEqual(v.lines()[0], "P0")
        v.key("\x1b")
        self.assertEqual(v.mode, "list")
        self.assertEqual(v.key("M"), "palette:import.kit")
        self.assertEqual(P.palette.by_key("L").name, "view.rules")
        overlay = "\n".join(P.help_lines(60, 80))
        self.assertIn("L  Rules", overlay)
        self.assertIn("M  Import roles, rules or caps", overlay)

    def test_import_screen_dry_run_then_apply(self):
        with project(CFG) as root:
            src = root.parent / "PINNED.md"
            src.write_text("P1\n")
            answers = iter(["2", str(src), "n", ""])
            out = io.StringIO()
            K.open_screen(root, ask=lambda _: next(answers), out=out)
            self.assertIn("dry run", out.getvalue())
            self.assertFalse((root / ".agentrykit/rules/pinned.md").exists())
            answers = iter(["2", str(src), "y", ""])
            K.open_screen(root, ask=lambda _: next(answers), out=io.StringIO())
            self.assertEqual((root / ".agentrykit/rules/pinned.md").read_text(), "P1\n")


class ParserShare(unittest.TestCase):
    def test_import_command_shared_with_another_module(self):
        import argparse
        p = argparse.ArgumentParser()
        sub = p.add_subparsers(dest="command")
        other = sub.add_parser("import")
        osub = other.add_subparsers(dest="import_cmd")
        osub.add_parser("board")
        K.register(sub)
        self.assertIn("caps", osub.choices)
        self.assertIn("board", osub.choices)


if __name__ == "__main__":
    unittest.main()

