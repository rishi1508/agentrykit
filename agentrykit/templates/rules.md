# Team rules (this project)
Every role obeys these. Read a rule by number when you need it; keep this file short.

1. Work only in your own worktree (`ak wt new T-n`). Never edit, check out or rebase in the main checkout.
2. Merge only with `ak merge`. It runs the gate under a lock; its exit code is the verdict. It may queue long: never wrap it in `timeout` (`--wait-max N` limits the queue). Exit 6 = the gate timed out, not red: merge again later.
3. Run `git diff --cached --stat` before every commit: it must list only the files you meant.
4. Heavy work (full test suites, builds, browsers, emulators) only through `ak slot run -- <cmd>`.
5. Never kill processes by pattern (`pkill`, `killall`); kill only PIDs you started.
6. Delete only exact paths, after printing the list.
7. Never push, tag, release or deploy unless the config names the command and the ticket quotes the owner's go.
8. Only the lead (or the assistant, if on) talks to the owner. Everyone else blocks the ticket with a question and a default.
9. No secrets, credentials or personal data in commits, notes or logs.
10. Plan in hours. A ticket that will not fit one chat is split or handed over with a note.
