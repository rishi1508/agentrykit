"""A delete that Claude Code would stop the chat on is refused first, with the spelling that passes."""
import contextlib
import io
import json
import os
import unittest
from unittest import mock

from agentrykit import guard

LIT = "S=/tmp/x/scratchpad; "


class UnsureDelete(unittest.TestCase):
    def why(self, cmd, role="developer", **more):
        with mock.patch.dict(os.environ, {"AGENTRYKIT_ROLE": role}):
            return guard.decide({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": "/tmp"},
                                {"role": role, "mode47": True, "approvals": {}, **more})

    def test_what_stops_a_chat_is_refused_with_the_right_spelling(self):
        for cmd, right in (
                (LIT + "rm -f $S/old.kt $S/{ins.kt,run.sh}", '"${S:?}"/{ins.kt,run.sh}'),
                ("V=/a/versions; for v in 1 2; do rm -f \"$V/$v\"; done", '"${V:?}"/"${v:?}"'),
                ("for d in a b; do rm $W/$d/node_modules; done", '"${W:?}"/"${d:?}"/node_modules'),
                (LIT + "ls && rm -rf ${S}/*", '"${S:?}"/*'),
                (LIT + "nice -n 19 rm -f $S/[a-z]*.res", '"${S:?}"/[a-z]*.res'),
                ("D=$(dirname $F); rmdir $D", '"${D:?}"'),
                ("sh -c 'rm -rf $A/$B'", "Inside sh -c write the full path without variables"),
                ("(cd /tmp/x && rm -rf $A/$B)", '"${A:?}"/"${B:?}"')):
            why = self.why(cmd)
            self.assertIn(right, why or "", cmd)
            self.assertNotIn("old.kt", why)

    def test_harmless_deletes_go_through(self):
        for cmd in ("rm -rf /tmp/x/a /tmp/x/{b,c} /tmp/x/*.log", "rm -f a.txt", "rm -rf build/*",
                    'rm -rf "${S:?}"/{a,b} "${S:?}/$n" ${S:?}/*', 'rm -rf "${D:?}"',
                    LIT + "rm -f $S/a.log $S/out/b-*.png", 'T=$(mktemp -d); cp a "$T"; rm -rf "$T"', LIT + "rm -rf $S",
                    LIT + "for n in 1 2; do rm -f $S/run-$n.log; done",
                    LIT + "ls $S/{a,b} $S/*; echo \"rm $S/*\"", "git rm -r --cached $A/$B",
                    "cat > run.sh <<'X'\nrm -rf $A/$B\nX", "npm run rm -- $A/$B"):
            self.assertIsNone(self.why(cmd), cmd)

    def test_the_spelling_it_names_passes(self):
        why = self.why("rm -rf $A/$B/x $S/{a,b}")
        self.assertIsNone(self.why("rm -rf " + why.split("write ")[1].split(" or ")[0]))

    def test_only_kit_chats_and_what_it_cannot_read_is_left_to_the_others(self):
        self.assertIsNone(self.why("rm -rf $A/$B", role=""))
        self.assertIsNone(self.why("rm -rf $A/$B 'x"))

    def test_the_hook_blocks_with_the_spelling_as_its_last_words(self):
        """The hook only reads the text of a command; nothing is ever run here."""
        for cmd, rc in ((LIT + "rm -f $S/{a,b}", 2), ("rm -f /tmp/x/{a,b}", 0)):
            err = io.StringIO()
            event = {"tool_name": "Bash", "cwd": "/tmp", "tool_input": {"command": cmd}}
            with mock.patch.dict(os.environ, {"AGENTRYKIT_ROLE": "developer"}), contextlib.redirect_stderr(err):
                self.assertEqual(guard.hook_main(io.StringIO(json.dumps(event))), rc, cmd)
            self.assertEqual(err.getvalue().strip().endswith('"${S:?}"/{a,b} or the full path without variables'), rc == 2)

    def test_it_only_says_no(self):
        """A right spelling lifts none of the other rules."""
        with mock.patch.dict(os.environ, {"AGENTRYKIT_ROLE": "developer"}):
            p = {**guard.load_policy(None), "mode47": False}
            why = guard.decide({"tool_name": "Bash", "tool_input": {"command": 'rm -rf "${HOME:?}"/x'}, "cwd": "/tmp"}, p)
        self.assertIn("rm -r", why or "")


if __name__ == "__main__":
    unittest.main()
