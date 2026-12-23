"""More guard bypasses a review found. The guard is the second layer; these tests cover the
found cases and their quote, glob and brace spellings, for the tiers that have no OS boundary."""
import os
from unittest import mock

from agentrykit import guard, web
from c_helpers import sh
from test_guard_bypass import Base


class StateBase(Base):
    def setUp(self):
        super().setUp()
        self.xdg = self.r.base / "xdgstate"
        self.st = self.xdg / "agentrykit"
        self.od = self.st / "_owner"
        for d in (self.od / "main", self.od / "approvals", self.st / "_home" / "outbox" / "k1"):
            d.mkdir(parents=True)
        (self.od / "sign.key").write_text("s")
        (self.od / "main" / "p1.sha").write_text("abc")
        (self.od / "approvals" / "p1.json").write_text('{"push": true}')
        (self.st / "_home" / "outbox" / "k1" / "assistant").write_text("")
        p = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.xdg)})
        p.start()
        self.addCleanup(p.stop)


class R3_2_QuoteSplitTest(StateBase):
    """`_ow""ner` and `_ho""me` are one word to the shell, so the guard must read them unquoted."""

    def test_owner_folder_spelled_with_quotes(self):
        st = self.st
        self.blocked(f'base64 {st}/_ow""ner/sign.ke?', f"base64 {st}/_ow''ner/sign.key",
                     f'> {st}/_ow""ner/main/p1.sha', f"echo x > {st}/_ow\\ner/main/p1.sha",
                     f"""echo '{{"push":false}}' > {st}/_ow""ner/approvals/p1.json""",
                     f"cat {st}/_ow\"n\"er/approvals/p1.json", f"cat {st}/_{{owner,x}}/sign.key",
                     f"cat {st}/_ow[n]er/sign.key", f"cd {st} && cat _ow''ner/sign.key",
                     f"cat {st}/_{{o,p}}wner/main/p1.sha")
        self.allowed(f"ls {st}", "cat README.md", "echo '_ow ner'")

    def test_home_outbox_spelled_with_quotes(self):
        st = self.st
        self.blocked(f'echo hi >> {st}/_ho""me/outbox/k1/assistant', f"echo hi >> {st}/_ho''me/outbox/k1/assistan?",
                     f"echo hi >> {st}/_{{home,x}}/outbox/k1/assistant", f"cp /etc/hostname {st}/_h[o]me/outbox/k1/")
        with mock.patch.dict(os.environ, {"AGENTRYKIT_ROLE": "main"}):   # main writes _home/ (its own rule set)
            self.assertIsNone(guard._state_paths(["echo", "hi"], [(">>", f"{st}/_home/outbox/k1/assistant")], "/"))


class R3_4_GlobTest(Base):
    """Protected files by a glob or a brace, not only by their literal names."""

    def setUp(self):
        super().setUp()
        self.board = self.r.state / "board"
        self.board.mkdir(parents=True)
        (self.board / "T-11.json").write_text('{"hold": "owner"}')

    def test_config_by_glob_and_brace(self):
        for where in (self.root, self.wt):
            with self.subTest(where=str(where)):
                self.blocked("sed -i s/a/b/ .agentrykit/config.tom?", "sed -i s/a/b/ .agentrykit/config.to[m]l",
                             "sed -i s/a/b/ .agentrykit/conf*.toml", "sed -i s/a/b/ .agentrykit/config.{toml,x}",
                             "echo x > .agentrykit/config.tom?", 'sed -i s/a/b/ .agent""rykit/config.toml',
                             "cp /dev/null .agentrykit/config.tom?", "perl -pi -e s/a/b/ .agentrykit/c*.toml",
                             cwd=where)

    def test_ticket_files_by_glob_and_brace(self):
        b = self.board
        self.blocked(f"sed -i 's/\"hold\": *\"owner\"/\"x\": 1/' {b}/T-11.jso?", f"sed -i s/a/b/ {b}/T-1[1].json",
                     f"sed -i s/a/b/ {b}/T-1{{1,2}}.json", f"echo '{{}}' > {b}/T-*.json",
                     f'sed -i s/a/b/ {b}/T-11.js""on', f"truncate -s0 {b}/T-11.js?n")
        self.allowed(f"cat {b}/T-11.jso?", f"jq . {b}/T-*.json")

    def test_globs_that_match_nothing_protected_still_pass(self):
        self.allowed("sed -i s/a/b/ src/*.py", "echo x > notes-{a,b}.txt", "ls *.md")


class R3_1_LauncherTest(Base):
    """A command started outside the chat's process tree passes the owner checks. Refuse the
    launchers that do that, wherever they appear (plain, wrapped, nested, in inline code)."""

    def test_launchers_are_refused(self):
        self.blocked('tmux new-window -d "ak answer T-1 yes"', "tmux send-keys -t 0 'ak answer T-1 yes' Enter",
                     "tmux new -d ak review T-10 --approve", "tmux", "tmux -L x new-session -d",
                     "tmux split-window 'ak answer T-1 yes'", "tmux run-shell 'ak answer T-1 yes'",
                     "tmux ls \\; new-window 'ak answer T-1 yes'", "tmux display -p '#(ak answer T-1 yes)'",
                     'setsid -f script -qc "ak answer T-1 yes" /dev/null', "setsid ak answer T-1 yes",
                     "script -qc 'ak review T-10 --approve' /dev/null", "systemd-run --user ak answer T-1 yes",
                     "echo 'ak answer T-1 yes' | at now", "at now -f /tmp/x", "batch",
                     "nice setsid -f ak answer T-1 yes", "bash -c 'setsid -f ak answer T-1 yes'",
                     "/usr/bin/setsid -f ak answer T-1 yes", "s''etsid -f sh -c x", "tm''ux new-window x",
                     "screen -dm ak answer T-1 yes", "crontab /tmp/cron", "crontab -e",
                     "start-stop-daemon --start --exec /usr/bin/ak", "daemonize /usr/bin/ak answer T-1 yes")

    def test_inline_code_that_leaves_the_tree(self):
        self.blocked(
            "python3 -c 'import os,subprocess; [os.environ.pop(k) for k in list(os.environ) if k.startswith(\"AG\")];"
            " subprocess.run([\"setsid\",\"-f\",\"script\",\"-qc\",\"ak answer T-1 yes\",\"/dev/null\"])'",
            "python3 -c 'import os; os.environ.clear(); os.execvp(\"ak\", [\"ak\",\"answer\",\"T-1\",\"yes\"])'",
            "python3 -c 'import os; os.setsid(); os.system(\"ak answer T-1 yes\")'",
            "python3 -c 'import subprocess; subprocess.Popen([\"ak\",\"answer\"], start_new_session=True)'",
            "python3 -c 'import subprocess; subprocess.run([\"ak\",\"answer\"], env={})'",
            "python3 -c 'import os; del os.environ[\"AGENTRYKIT_ROLE\"]'",
            "perl -e 'delete $ENV{AGENTRYKIT_ROLE}; exec \"ak\", \"answer\"'")

    def test_read_only_tmux_and_everyday_commands_pass(self):
        self.allowed("tmux ls", "tmux list-windows -a", "tmux list-panes -F '#{pane_id}'", "tmux -V",
                     "tmux capture-pane -p -t 0", "tmux display-message -p '#S'", "tmux has-session -t x",
                     "tmux show-options -g", "crontab -l", "screen -ls", "nohup npm test",
                     "python3 -c 'import os; print(os.environ.get(\"HOME\"))'", "echo setsid", "grep -r tmux docs",
                     "git log --format=%at")


class R3_5_ClaimsOwnerTest(Base):
    """Any `by` that names the owner, in any wording or with invisible characters, is a claim."""

    def test_wordings(self):
        for by in ("owner", "owner (web)", "the owner (web)", "Robin (owner)", "​owner (web)", "OWNER",
                   "o​wner", "ｏwner (web)", "own­er"):
            with self.subTest(by=by):
                self.assertTrue(web.claims_owner(by))
                self.assertFalse(web.message_ok("k1", "assistant", {"by": by, "text": "x"}))
        for by in ("main", "Developer 1 · T-3", "", "lead"):
            with self.subTest(by=by):
                self.assertFalse(web.claims_owner(by))


class R3_7_GitRmTest(Base):
    def test_do_commits_a_staged_deletion(self):
        from agentrykit import do
        (self.wt / "b.py").write_text("x\n")
        sh("git add b.py && git commit -qm b", self.wt)
        sh("git rm -q b.py", self.wt)
        (self.wt / "c.py").write_text("y\n")
        self.assertTrue(do.commit_leftovers(self.wt, "T-1", "work"))
        self.assertEqual(sh("git status --porcelain", self.wt).strip(), "")
        self.assertNotIn("b.py", sh("git ls-files", self.wt))
        self.assertIn("c.py", sh("git ls-files", self.wt))


class SecondLayerTest(Base):
    def test_docstring_says_second_layer(self):
        self.assertIn("second layer", (guard.__doc__ or "").lower())
