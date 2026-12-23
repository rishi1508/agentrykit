"""The strict tier decides the owner by uid, not by environment or ancestors; trust
hashes live in the owner's own state (_owner/trust/), with the old project-state file still read until then.

The two-uid tests proper (an attack run as a real ak-agent) are the boundary tests; here the
uid and the user database are faked, which is the contract this module promises."""
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import config as C
from agentrykit import owner
from agentrykit import ownerstate
from agentrykit import strict as S
from agentrykit import trust as T
from agentrykit import util

ME = os.getuid()
OTHER = ME + 54321          # no such user on the test machine


class TTY(io.StringIO):
    def isatty(self):
        return True


def users(*names):
    """Pretend these users exist (getpwnam), and that uid OTHER is the first one when asked by uid."""
    import pwd
    real_nam, real_uid = pwd.getpwnam, pwd.getpwuid

    def nam(n):
        if n in names:
            return mock.Mock(pw_name=n, pw_uid=OTHER)
        return real_nam(n)

    def byuid(u):
        if u == OTHER and names:
            return mock.Mock(pw_name=names[0], pw_uid=OTHER)
        return real_uid(u)
    return mock.patch.multiple("pwd", getpwnam=nam, getpwuid=byuid)


class Terminal:
    """stdin and stdout are a terminal, as at the owner's own shell."""
    def __enter__(self):
        self.p = mock.patch.multiple("sys", stdin=TTY(), stdout=TTY())
        self.p.start()

    def __exit__(self, *a):
        self.p.stop()


class TierTest(unittest.TestCase):
    def test_nothing_set_up_is_guard_only(self):
        self.assertEqual(S.tier(), S.GUARD_ONLY)
        self.assertIsNone(S.owner_uid())
        self.assertIsNone(S.is_owner())

    def test_strict_record_with_the_agent_user_present(self):
        S.record(S.STRICT)
        with users(S.AGENT_USER, S.GATE_USER):
            self.assertEqual(S.tier(), S.STRICT)
            self.assertEqual(S.owner_uid(), ME)
            self.assertTrue(S.is_owner())

    def test_record_is_owner_only_on_disk(self):
        f = S.record(S.STRICT)
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(f.parent.stat().st_mode), 0o700)
        self.assertEqual(f.parent, ownerstate.owner_dir())

    def test_strict_without_the_agent_user_is_not_a_boundary(self):
        """A same-user chat that writes the record cannot switch the env checks off: no ak-agent, no strict."""
        S.record(S.STRICT)
        with users():
            self.assertEqual(S.tier(), S.GUARD_ONLY)
            self.assertIsNone(S.is_owner())

    def test_a_record_naming_another_uid_than_its_file_owner_is_ignored(self):
        S.record(S.STRICT, uid=OTHER)          # the file is ours, but it claims OTHER is the owner
        with users(S.AGENT_USER):
            self.assertEqual(S.tier(), S.GUARD_ONLY)

    def test_a_group_or_world_writable_record_is_ignored(self):
        f = S.record(S.STRICT)
        os.chmod(f, 0o620)
        with users(S.AGENT_USER):
            self.assertEqual(S.tier(), S.GUARD_ONLY)

    def test_junk_records_are_guard_only(self):
        for text in ("", "[]", '{"tier": "strict", "owner_uid": "0"}', '{"tier": "strict", "owner_uid": true}',
                     '{"tier": "nonsense", "owner_uid": %d}' % ME):
            S.safety_file().parent.mkdir(parents=True, exist_ok=True)
            S.safety_file().write_text(text)
            os.chmod(S.safety_file(), 0o600)
            with users(S.AGENT_USER):
                self.assertEqual(S.tier(), S.GUARD_ONLY, text)

    def test_contained_is_read_back(self):
        S.record(S.CONTAINED)
        self.assertEqual(S.tier(), S.CONTAINED)
        self.assertIsNone(S.owner_uid())
        self.assertIsNone(S.is_owner())

    def test_bad_tier_is_refused(self):
        with self.assertRaises(ValueError):
            S.record("lenient")

    def test_running_as_the_agent_user_is_strict_whatever_its_home_says(self):
        """ak-agent's own XDG state has no record (or one it wrote): it is strict and never the owner."""
        with users(S.AGENT_USER), mock.patch("os.getuid", return_value=OTHER):
            self.assertEqual(S.tier(), S.STRICT)
            self.assertFalse(S.is_owner())
            S.record(S.STRICT, uid=OTHER)              # its own forged record (not the file's owner anyway)
            self.assertFalse(S.is_owner())
            self.assertIsNone(S.owner_uid())


class StrictOwnerTest(unittest.TestCase):
    """owner.refusal and owner.chat_role in strict mode: uid, then terminal; no env, no ancestors."""

    def setUp(self):
        S.record(S.STRICT)
        self.u = users(S.AGENT_USER, S.GATE_USER)
        self.u.start()
        self.addCleanup(self.u.stop)

    def test_the_owner_uid_at_a_terminal_passes_even_with_chat_variables(self):
        """The owner's own AI session is the owner's uid; the variables decide nothing."""
        with Terminal(), mock.patch.dict(os.environ, {"AGENTRYKIT_ROLE": "developer", "CLAUDECODE": "1"}), \
                mock.patch.object(owner, "ancestor_role", lambda: "developer"):
            self.assertIsNone(owner.chat_role())
            self.assertIsNone(owner.refusal("ak answer"))

    def test_the_owner_uid_still_needs_a_terminal(self):
        with mock.patch.multiple("sys", stdin=io.StringIO(), stdout=io.StringIO()):
            self.assertIn("not a terminal", owner.owner_only("ak answer"))

    def test_another_uid_is_refused_for_the_uid_reason_however_it_was_started(self):
        """The launcher list in miniature: a scrubbed environment and no chat above (setsid, env -i,
        a double fork) all look the same here; the uid is what refuses."""
        clean = {k: v for k, v in os.environ.items() if k not in owner.AGENT_ENV}
        with Terminal(), mock.patch("os.getuid", return_value=OTHER), mock.patch.dict(os.environ, clean, clear=True):
            why = owner.refusal("ak answer")
            self.assertIn(f"uid {OTHER}", why)
            self.assertIn("strict", why)
            self.assertEqual(owner.chat_role(), "chat")
            self.assertTrue(owner.in_chat())

    def test_another_uid_keeps_its_role_name_for_display(self):
        with mock.patch("os.getuid", return_value=OTHER), mock.patch.dict(os.environ, {"AGENTRYKIT_ROLE": "reviewer"}):
            self.assertEqual(owner.chat_role(), "reviewer")

    def test_trust_approve_is_refused_to_another_uid(self):
        with tempfile.TemporaryDirectory() as d, mock.patch("os.getuid", return_value=OTHER):
            with self.assertRaises(T.TrustError):
                T.approve(Path(d), {"commands": {"gate": "true"}})


class GuardOnlyUnchangedTest(unittest.TestCase):
    """Outside strict mode the env and ancestor checks are what they were (owner_only: ak answer, 47 on, strict on|off;
    owner.refusal itself no longer refuses a chat)."""

    def test_env_role_still_refuses(self):
        with Terminal(), mock.patch.dict(os.environ, {"AGENTRYKIT_ROLE": "developer"}):
            self.assertIn("developer chat", owner.owner_only("ak answer"))

    def test_ancestor_role_still_refuses(self):
        with Terminal(), mock.patch.object(owner, "ancestor_role", lambda: "chat"):
            self.assertIn("a chat", owner.owner_only("ak answer"))

    def test_owner_at_a_terminal_passes(self):
        with Terminal():
            self.assertIsNone(owner.refusal("ak answer"))


CONFIG = '[project]\nname = "acme"\n[commands]\ngate = "touch GATE_RAN"\n'


class TrustMoveTest(unittest.TestCase):
    """Trust hashes: written to _owner/trust/<project-id>.json; the old <state>/trust.json still read."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ)          # AGENTRYKIT_TRUST=all (CI) would approve everything
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(T.ENV, None)
        self.root = Path(self.tmp.name) / "acme"
        util.run(["git", "init", "-q", "-b", "main", str(self.root)], check=True)
        (self.root / ".agentrykit").mkdir()
        (self.root / ".agentrykit" / "config.toml").write_text(CONFIG)
        self.old = util.state_dir(self.root) / T.FILE
        self.new = ownerstate.owner_dir() / "trust" / f"{util.project_id(self.root)}.json"

    def cfg(self):
        return C.load(self.root)

    def test_approve_writes_the_owner_file_only(self):
        f = T.approve(self.root, self.cfg())
        self.assertEqual(f, self.new)
        self.assertTrue(self.new.is_file())
        self.assertFalse(self.old.exists())
        self.assertEqual(stat.S_IMODE(self.new.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.new.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(ownerstate.owner_dir().stat().st_mode), 0o700)
        self.assertTrue(T.allowed(self.root, self.cfg(), "commands.gate"))

    def test_an_old_approval_is_still_read(self):
        self.old.write_text(json.dumps({"commands": {"commands.gate": T._hash("touch GATE_RAN")}}))
        self.assertTrue(T.allowed(self.root, self.cfg(), "commands.gate"))
        self.assertFalse(self.new.exists())          # reading never writes

    def test_the_new_file_wins_over_the_old_one(self):
        """Once the owner approved in the new place, an old-place file (a chat could write the project state dir
        in the non-strict tiers) cannot approve anything."""
        (self.root / ".agentrykit" / "config.toml").write_text('[project]\nname = "acme"\n')
        T.approve(self.root, self.cfg())                                 # new file: nothing approved
        (self.root / ".agentrykit" / "config.toml").write_text(CONFIG)
        self.old.write_text(json.dumps({"commands": {"commands.gate": T._hash("touch GATE_RAN")}}))
        self.assertFalse(T.allowed(self.root, self.cfg(), "commands.gate"))

    def test_a_worktree_shares_the_main_checkouts_approval(self):
        T.approve(self.root, self.cfg())
        g = ["git", "-C", str(self.root), "-c", "user.email=a@b", "-c", "user.name=a"]
        util.run(g + ["add", "-A"], check=True)
        util.run(g + ["commit", "-q", "-m", "x"], check=True)
        wt = Path(self.tmp.name) / "wt"
        util.run(g + ["worktree", "add", "-q", "-b", "t1", str(wt)], check=True)
        self.assertTrue(T.allowed(wt, C.load(wt), "commands.gate"))


if __name__ == "__main__":
    unittest.main()
