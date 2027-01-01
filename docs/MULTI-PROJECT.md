# More than one project

One machine, many repos, one assistant over all of them. Each project keeps its own board, team and
rules; a machine-wide **main chat** (you name it) watches every board, splits one worker budget across
the projects by priority, and brings the decisions that need you to one place.

```bash
ak                      # in ~: Home (same as `ak home`); in a set-up project: its cockpit
ak projects list        # every project, its priority and ticket counts
ak home web             # the local page: overview + your decision queue
```

## 1. The registry

`ak init` registers the project on this machine (named after its folder). The list lives in
`projects.toml` in your user config dir (`~/.config/agentrykit/`, mode 0600), next to `profile.toml`;
you can edit it by hand, but the commands below keep it locked and consistent.

```bash
ak projects list [--json]                    # name, priority, new/run/blocked/review, workers, last activity
ak projects add ../docs-site --priority low  # register a project that was set up before
ak projects add ../shop-admin --parent shop  # ... as a child project of shop
ak projects set shop-admin --parent none     # move it under another top-level project, or back to the top
ak projects remove docs-site                 # forget it; its .agentrykit/ and state stay
ak projects priority acme-app high           # first | high | normal | low
ak projects pause acme-app                   # no new worker chats; messages and timers still reach its main chat
ak projects pause acme-app --until-window    # the same, lifted by itself when the 5-hour usage window resets;
                                             # over an hour away: worker chats are asked to hand over first
ak projects resume acme-app
ak projects rename acme-app shop             # see §6
```

A project is named by its name, its key or its path. A row whose folder no longer has
`.agentrykit/config.toml` shows as `missing` and is never deleted for you. No `projects.toml` at all
means every command behaves exactly as for a single project. `ak doctor` says when the current project
is not registered (`ak projects add .`), and `ak uninstall --purge` forgets the row.

Child projects are one level deep: a project may sit under a top-level project (`parent` in its row),
and a parent cannot itself be a child, so no cycle can form. The web page shows a child under its
parent, and a parent's view includes its children's tickets. If the parent is removed, the child shows
at top level and `ak doctor` in the child warns (`ak projects set <key> --parent none` clears it).

## 2. Home

Bare `ak` (or `agentrykit`) goes by the folder you type it in: in your home folder (`~`) it opens Home; in a
folder set up with `ak init`, or any folder inside it (a worktree too), it opens that project's cockpit; anywhere
else it starts nothing and shows `agentrykit init` / `agentrykit init --yes`, what init does, and `git init` when
the folder is not a repo yet.

`ak` with no command in `~`, or `ak home` anywhere, opens the tmux session
`agentrykit-home`:

```
┌─────────────── Asha (main chat) ─────────────────┬──────────────────────────────────────────┐
│                                                  │ NEEDS YOU                              1 │
│                                                  │ ● Approve a new colour         docs-site │
│                                                  │                                          │
│                                                  │ WORKING NOW                              │
│                                                  │ ● acme-app   Card payments       working │
│                                                  │ ○ docs-site  Next: Intro page    waiting │
│                                                  │ 2 projects quiet                         │
│                                                  │                                          │
│                                                  │ CLAUDE LEFT                              │
│                                                  │ 5 hours  ██████████████░░░░░░░░░░░   57% │
│                                                  │          back to full 15:50              │
│                                                  │ Week     █████████░░░░░░░░░░░░░░░░   38% │
│                                                  │          back to full Sun 13:30          │
└──────────────────────────────────────────────────┴──────────────────────────────────────────┘
```

- **The side pane** fits any width and height: drag its border and it redraws as you go. Home opens it next time at
  the width you left. Click a line, or press ↑ ↓ and Enter in the pane, to open that project's tab (the Claude part
  opens the status tab, with every number); it never types into a chat. `ak home panel` prints it once. Every project's Assistant page has the Claude and
  computer part under its board (`ak home panel usage`).
- **THIS COMPUTER** in the side pane shows CPU and memory, each as one bar: `▚` tests and builds (what runs through
  `ak slot run` or a merge's gate, and heavy work beside the queue once it was moved, with the projects' names), `█` chats with all they started, also when the program that started it has ended, `▒`
  AgentryKit itself (panes, watchers, helpers), `▓` other programs, `░` free. A click opens the
  status tab with the figures per project, per chat and the largest other programs; `ak load` prints them. One reading
  serves all panes, about every 10 s. Memory that only holds cached files is free. On Linux a container counts for a
  project when its compose folder lies in it. On macOS, or with a tmux that gives panes no cgroup, programs are read one
  by one once a minute, and short jobs in between can count as other programs.
- A line under NEEDS YOU is the first sentence of the ticket's question (`ak board set T-4 --ask-owner --note "..."`)
  when that is plain words; otherwise it says "Answer a question in docs-site".
- **First run** asks "What should I call your assistant?" (default "Assistant"). Change it later with
  `ak home rename <name>` or the settings screen's Home section ([SETTINGS](SETTINGS.md)).
- The main chat reads every board, talks to each project's Assistant, acts directly when that is faster
  (§5), and asks you about one decision at a time. It runs only `ak` commands and read-only `git`; it
  never edits project files ([SAFETY](SAFETY.md)).
- `ak home` also starts the **machine ticker** and the **web page** when they are not running.
  `ak home down` closes all three.

## 3. Each project's Assistant: started when needed, closed when idle

Every project has one top chat, "{project}'s Assistant" ([USER-TYPES](USER-TYPES.md#the-top-chat)).
With Home open you do not start them yourself. The machine ticker (`ak home tick`, every
`home.tick_sec` = 30 s) starts a project's Assistant (headless, no window to attach) when:

- you or the main chat sent it a message (a stopped project keeps it until `ak resume`);
- the project has queued tickets and a worker allotment above 0;
- a ticket went blocked or review and its Assistant is not running.

It closes an Assistant after the project's `lead.idle_close_min` (when its config sets one; else Home's `idle_close_min`, 20; 0 = never) minutes with no new output, no board change, no
waiting message, no worker of that project running and no background command or watch of the chat's own. The next start reads the board, so nothing is
lost. The main chat itself never idle-closes while Home is open.

A chat's own timers (Claude Code's reminders and self-paced loops) live inside the chat and do not fire while it is
closed. So a chat with a timer due in the next 15 minutes is not closed, and the ticker keeps the later ones: when one
is due it arrives as a message signed "your own timer", which starts the chat, also after `ak down`. A script or
watcher that runs inside the chat does end with it; start such work detached and let it end with
`ak projects say <project> "..." --reminder`.

```bash
ak home tick status          # is the ticker running (pid)
ak home tick --once          # one pass, print what it did
ak home tick --dry-run       # what it would do, change nothing
ak home unit                 # a systemd user unit, if you want it running without Home
```

**Morning digest.** Once a day, on its first pass after `[home] digest_hour` (7; -1 = never), the ticker writes
`_home/digest.md` (under `~/.local/state/agentrykit/`): one short section per project, newest first, from what the
kit recorded since the last digest (else since 18:00 the day before): board notes and status changes, merges,
main-check results, urgent channel posts, and Home's `ak home say` posts. Projects with nothing are listed as
quiet. No chat memory is needed; nothing is sent anywhere.

```bash
ak home digest                     # build it now (since the last digest)
ak home digest --since 18:00 --print   # a chosen cutoff (HH:MM or an ISO time), printed too
```

## 4. One budget, split by priority

`[home] max_chats` (16) is the worker cap for **all** projects together. Every tick the ticker splits it
and writes `_home/allot.json`; each project's dispatch starts at most
`min(limits.max_chats, its allotment)` workers.

- **Weights:** high 3, normal 2, low 1; a project set to `first` takes what it needs before all others. A share bigger than a project needs flows on to the others.
  Paused projects get 0. Ties are broken by project key, so the split is the same every time.
- **Pacing:** the ticker aims for `[home] pace_target_pct` (85) of each usage window (`5h` and `7d`).
  A window at the target means no new starts (running workers finish); a window whose burn rate would
  pass the target before it resets gets fewer slots. The tightest window wins. For the 5-hour window the
  ticker measures what one running chat really uses per hour (`_home/chat-cost.json`, the last hour) and allows
  as many chats as reach the target just at the reset.
- **Running workers are never stopped** by a smaller allotment; it only holds back new starts.
- **Usage figures** come from the first of: a plugin's `usage` hook ([PLUGINS](PLUGINS.md));
  `capacity.usage_command` (a command printing usage JSON); an estimate from `capacity.window_tokens`
  (`{"5h" = n, "7d" = n}`) and your token logs ([CONFIG](CONFIG.md)); the Status tab's own
  readings of Claude Code's `/usage` screen. With none of these yet, the plain `max_chats` cap (a ceiling,
  16 by default). A worker that hits a rate limit marks the login limited until the window resets.
- An `allot.json` older than 5 minutes is ignored (dispatch falls back to `limits.max_chats`);
  `ak doctor` warns when that happens while Home is open.

Example: 6 slots and three busy projects, high / normal / low → 3, 2 and 1. If the high one needs only
1, the other two share the remaining 5 (3 and 2).

## 5. Acting in another project (and the audit trail)

From anywhere, without opening the project:

```bash
ak projects act acme-app board set T-4 --priority P0     # verbs: add, set, requeue, claim
ak projects act acme-app board add --role developer --title "Fix the login redirect"
ak projects say acme-app "look at T-4 first"             # to its top chat
ak projects say acme-app T-7 "use the staging key"       # to a running worker
ak projects say acme-app "main is frozen" --fyi          # a note: no answer expected, starts no closed project
ak projects say acme-app "stop the release" --urgent     # not typed at once: tried again for 30 s, then first in line, after what you sent before it; also `ak home say`
ak projects say acme-app "night run is done" --reminder    # from a script a chat left running: its own reminder, starts it
ak home needs                                            # what projects need from you or Home; Home's messages without an answer
ak home needs close 3                                    # done (the project itself, Home or you)
```

Every `act` change leaves three marks: a note `[main] <verb> <args>` on the ticket (a new ticket gets
`from: main`), one line in that project's `logs/direct-actions.jsonl` with the ticket before and after,
and an event the project's watcher passes to its Assistant. `say` types into the live chat, or waits in
`_home/outbox/` until the ticker starts that Assistant. A worker is never started just to receive a
message.

## 6. Renaming a project

```bash
ak projects rename acme-app shop
```

One call renames it everywhere AgentryKit shows it: the project's config, the registry, the tmux
windows (the session is keyed by the folder and keeps its name), live chats (each gets `/rename` and one line saying the new name), open tickets'
owners, the board header ("formerly acme-app" for 7 days) and the main chat's notes. The folder, the git
repo and the state dir are untouched. Old ticket notes are history and keep the old name; every open
ticket gets a `renamed acme-app → shop` note instead. A half-done rename finishes when you run it again.
The settings screen's `project.name` does the same.

## 7. The web page and your decision queue

```bash
ak home web            # prints http://127.0.0.1:PORT/#k=<key>
ak home web --open     # and opens it
ak home web --stop
ak home web --rotate-key   # a new key: every link handed out so far stops working
ak home web --rotate-sign-key   # a new key for signing decisions: older answers stop counting as yours
ak home web --lan          # opt in: also open it from a phone on the same Wi-Fi (prints that link)
ak home web --local        # back to this computer only
```

`ak home` prints the page's address when it starts Home; `ak home web --open` opens it (`[home] open_browser = 1`
makes `ak home` open it too).
Bound to 127.0.0.1 unless you opt into the LAN. The key and the port stay the same across restarts, so a
bookmark keeps working, until you rotate the key. On the LAN anyone on the network who gets the link can
answer for you and the traffic is plain http: use it only on a network you trust, and rotate the key to cut
a phone off. The LAN side listens on the LAN address only (never 0.0.0.0) and takes its own key, good for 12 hours;
`ak home web --lan` makes a new one. Only you (never a chat) can rotate the key or open the page to the network. The key and the secret that signs your answers live
in `<state>/agentrykit/_owner/` (folder 0700, files 0600), outside `_home/` and every project; the guard
keeps chats out of that folder, and `ak home web` shows the key only to you: run from a chat it prints
the bare address and `--open` refuses. An answer a chat writes into a ticket itself has no valid
signature: the ticket stays in your queue, marked, and `ak board show` says it is not yours. (Chats run
as your Unix user, so this holds only while the guard is on.) Every request needs the key, and changes
also need the page's own Origin, so another website open in the same browser cannot approve anything. Port:
`[home] web_port` (0 = a free one). Light and dark follow your system; it works at phone width.

The page shows the project table and **one queue** of what waits on you, across all projects:

- every blocked ticket, and reviews flagged for you (`ak board set T-4 --status review --ask-owner --note
  "which port?"`): the same tickets `ak status` and Home count as needing you;
- order: project priority, ticket priority (P0 first), blocked before review, oldest first;
- each item: project, title, who asks and how long ago, the question (the note given with `--ask-owner`),
  the ticket's plain summary (the first paragraph of its scope), the change in numbers (files, lines added
  and removed) with **See the change** opening the diff one fold per file with line numbers, screenshots /
  recording, and what each answer does ("If you approve: the top chat merges it into main ...") before you
  press it.

Under the queue, a **board** shows one project's tickets as columns (queued, working, blocked, review, the
last 10 done); a ticket that waits on you is outlined. On a phone the columns scroll sideways.
**Tell me when something needs me** asks for desktop notifications (on loopback; browsers refuse them on
plain-http LAN addresses): a new decision then shows as a notification while the tab is in the background,
which then checks every 30 seconds. Phone push is designed, not built: [PHONE-PUSH.md](PHONE-PUSH.md).

Keys: `j`/`k` move, `a` goes to Approve (Enter confirms), `x` reject, `r` reply (Send or Ctrl+Enter
sends, Enter is a new line, Esc cancels), `o` open the evidence, `?` help. Every answer waits 5 seconds
with an **Undo**. The page says how old its data is and locks the buttons when it is offline; the tab
title shows how many decisions wait, and "Recent answers" lists your last ones. A decision is signed and
written on the ticket with a note, logged (`by: owner (web)`) and sent to that project's Assistant
through its outbox (a closed Assistant is started for it): **approve** a review → it merges under the
project's usual approval rules (the page never merges itself); **reject** → back to the worker with your
text; **any answer to a blocked ticket** → it goes back to its worker (in progress if that chat is still
open, otherwise queued again for the next worker).

Workers attach the evidence: `ak board attach T-4 shot.png --caption "login, dark"` or
`ak board attach T-4 --diff <branch>` (png, jpg, webp, gif, mp4, webm, txt, log, patch; up to
`limits.attachment_mb` (20) each, 10 per ticket).

## 8. Settings and checks

- The settings screen's **Home** section edits `[home]` in `projects.toml` (assistant name, `max_chats`,
  `pace_target_pct`, `web_port`, `tick_sec`); **This project** sets its priority and
  pause. Outside any project, `ak settings` opens Home ([SETTINGS](SETTINGS.md)).
- `ak doctor` in a project adds: registered or not; the one-time "the lead is now {project}'s Assistant"
  note; and, when Home is in use, whether the ticker and the web page run while Home is open, a stale
  `allot.json`, and the web key file's mode.
- Files: `projects.toml` (user config dir); `_home/` in the kit's state dir (`~/.local/state/agentrykit/_home/`:
  `overview.json`, `allot.json`, `web.json`, `outbox/`, the ticker's `pid` and `tick.log`).

Not covered: other machines or other users, renaming folders, a hosted web app.
