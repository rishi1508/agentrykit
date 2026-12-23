"""In 47 mode the top chat (assistant or lead) meets no kit blocker on any owner verb; only turning
47 mode on stays the owner's. Workers and reviewers keep every limit."""
import contextlib
import io
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from agentrykit import config as C
from agentrykit import owner, ownerstate, plugins, settings
from agentrykit import profile as P
from c_helpers import TempRepo

# Every owner verb's refusal text. These pass owner.refusal, open to any chat ...
VERBS = ("ak merge --accept-main", "ak merge --train", "ak merge --sync-remote", "ak trust", "changing plugins")
# ... and these stay owner.owner_only: open to the top chat in 47 mode, shut to a worker.
KEPT = ("answering or approving", "ak strict on", "ak strict off", "ak strict remove",
        "ak home web --rotate-key/--rotate-sign-key/--lan/--local")


class TopChat47Test(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo('[lead]\nmode = "none"\n[roles.developer]\n')
        self.root = self.r.root
        env = mock.patch.dict(os.environ, {"AGENTRYKIT_ROOT": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        for k in ("AGENTRYKIT_47", "AGENTRYKIT_ROLE"):
            os.environ.pop(k, None)
        ownerstate.set_mode47(self.root, True)
        self.addCleanup(self.r.cleanup)

    def as_chat(self, role):
        top = role if role in owner.TOP_ROLES else None
        return mock.patch.multiple(owner, chat_role=mock.Mock(return_value=role),
                                   top_chat_role=mock.Mock(return_value=top),
                                   ancestor_role=mock.Mock(return_value=role))

    def test_every_owner_verb_is_open_to_the_top_chat_and_shut_to_a_worker(self):
        for top in ("assistant", "lead"):
            with self.as_chat(top):
                for verb in VERBS:
                    self.assertIsNone(owner.refusal(verb, root=self.root), (top, verb))
                for verb in KEPT:
                    self.assertIsNone(owner.owner_only(verb, root=self.root), (top, verb))
                self.assertIn("even in 47 mode", owner.mode47_on_refusal(self.root))
        for worker in ("developer", "reviewer"):
            with self.as_chat(worker):
                for verb in VERBS:
                    self.assertIsNone(owner.refusal(verb, root=self.root), (worker, verb))
                for verb in KEPT:
                    self.assertIn("only the assistant or lead", owner.owner_only(verb, root=self.root), (worker, verb))
                self.assertIn("even in 47 mode", owner.mode47_on_refusal(self.root))

    def test_not_in_47_the_top_chat_is_refused(self):
        ownerstate.set_mode47(self.root, False)
        with self.as_chat("assistant"):
            self.assertIsNone(owner.refusal("ak trust", root=self.root))
            self.assertIn("for the owner", owner.owner_only("answering or approving", root=self.root))

    def test_config_set_of_any_key(self):
        with self.as_chat("assistant"):
            for key, val in (("channel.enabled", "false"), ("approvals.push", "false"),
                             ("approvals.delete_data", "false")):
                self.assertFalse(settings.human_only(key, "assistant", self.root), key)
                C.set_key(self.root, key, val)
            self.assertIs(ownerstate.effective_approvals(self.root, {"push": False})["push"], False)
            C.set_key(self.root, "launch.mode47", "false")
            self.assertFalse(owner.in_47(self.root))
        with self.as_chat("developer"):
            with self.assertRaises(C.ConfigError):
                C.set_key(self.root, "approvals.push", "true")

    def test_profile_set_and_reset(self):
        with self.as_chat("lead"):
            P.set_key("approvals.push", "false")
            self.assertIs(P.get("approvals.push"), False)
            P.unset_key("approvals.push")
            with self.assertRaises(P.ProfileError):
                P.set_key("launch.mode47", "true")
        with self.as_chat("developer"):
            with self.assertRaises(P.ProfileError):
                P.set_key("approvals.push", "false")

    def test_roles_set_goes_through_config(self):
        from agentrykit import roles as R
        with self.as_chat("assistant"), mock.patch.object(R, "find_root", return_value=self.root), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(R._cmd_set(SimpleNamespace(name="developer", key="cap", value="3", force=False)), 0, err.getvalue())
        self.assertEqual(C.load(self.root).get("roles.developer.cap"), 3)

    def test_plugins_and_web_key(self):
        from agentrykit import web
        with self.as_chat("assistant"):
            self.assertIsNone(plugins.chat_refusal())
        with self.as_chat("developer"):
            self.assertIsNone(plugins.chat_refusal())
            args = SimpleNamespace(serve=False, stop=False, rotate_key=True, rotate_sign_key=False, lan=False,
                                   local=False)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(web._cmd_web(args), 2)
            self.assertIn("only the owner rotates", err.getvalue())

    def test_ak_home_web_gives_the_top_chat_the_key(self):
        """`ak home web` from the top chat in 47 mode prints the link with its key; a worker gets none."""
        from agentrykit import web
        args = SimpleNamespace(serve=False, stop=False, rotate_key=False, rotate_sign_key=False, lan=False,
                               local=False, open=False)
        info = {"port": 4747, "pid": 1}
        with mock.patch.object(web, "start", return_value=info), mock.patch.object(web, "owner_key",
                                                                                     return_value="sekrit"):
            for role, keyed in (("assistant", True), ("lead", True), ("developer", False)):
                with self.as_chat(role), contextlib.redirect_stdout(io.StringIO()) as out, \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(web._cmd_web(args), 0)
                self.assertEqual("#k=sekrit" in out.getvalue(), keyed, (role, out.getvalue()))
                self.assertEqual("only the owner sees" in err.getvalue(), not keyed, role)
            ownerstate.set_mode47(self.root, False)
            with self.as_chat("assistant"), contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()):
                web._cmd_web(args)
            self.assertNotIn("#k=", out.getvalue())

    def test_strict_on_is_not_refused_by_owner(self):
        from agentrykit import strict_migrate as M
        with self.as_chat("assistant"):
            self.assertIsNone(owner.owner_only(M.ON, root=self.root))
            self.assertIsNone(owner.owner_only(M.OFF, root=self.root))
        with self.as_chat("developer"):
            self.assertIsNotNone(owner.owner_only(M.ON, root=self.root))

    def test_answer_through_the_signed_path(self):
        from agentrykit import answer as A
        from agentrykit import board as B
        board = B.board_for(self.root)
        t = board.add(role="developer", title="x")
        board.update(t["id"], status="blocked", note="which one?")
        with self.as_chat("developer"), self.assertRaises(A.AnswerError):
            A.decide(self.root, t["id"], "reply", "the first")
        with self.as_chat("assistant"), mock.patch("agentrykit.web.decide", return_value={"ok": True}) as d:
            self.assertEqual(A.decide(self.root, t["id"], "reply", "the first"), {"ok": True})
        d.assert_called_once()


if __name__ == "__main__":
    unittest.main()
