# Changelog

All notable changes. The format follows [Keep a Changelog](https://keepachangelog.com/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### New
- Heavy tests and builds wait in one queue for the whole machine: one at a time, or two when memory allows, with a
  short lane for quick ones. While you use the computer it can hold itself to one. The guard sends a chat that starts a
  heavy run directly to the queue; heavy work outside it gets the smallest share of the CPU.
- Whole test suites can run once a night; by day a merge runs only the tests of the changed piece and of risky areas.
- `ak slot day on` (off by default): by day, a run that took over 8 minutes last time goes on a night list by itself and
  runs at night. `ak slot night` shows the list; `ak slot allow` lets one ticket through until a time you give.
- A test command that was green on a commit is not run again on the same commit, and a run that waited an hour for its
  turn gives its place up (both are settings).
- `commands.gate_ready`: your own quick check that says whether a merge can start now. While it says no, others go first.
- `ak load`, the Home pane and the Status tab show what CPU and memory go to: tests, chats, the kit, other programs.
- `ak home times` says per project how long was spent building, testing, waiting and repairing.
- `ak cloud run` sends a test job to one of Claude's cloud machines (off by default). Only committed files go, after a
  check for keys, phone numbers and mail addresses; the result counts only when it comes from the job's own script.
- A parked ticket says what it waits for (a time, a ticket, a file, a person) and comes back by itself.
- A closed chat's own timers and reminders start it again when they are due.
- `--urgent` for messages between chats: tried for half a minute, then first in line.
- The memory guard names the chat and the program that use the most; the disk guard also clears left-over test folders.

### Better
- The kit itself uses far less CPU when nothing happens.
- The pane under a project's board shows Claude's limits and the computer's load.
- Open panes take new code by themselves when nobody is using them.
- Pages that chats open in the Ardia browser no longer come to the front of your window.
- A project closed on purpose stays closed until something new comes in.
- A project with an urgent ticket and no running chat gets one, also when the 5-hour budget is shared out already.
- Messages reach a chat that has a document panel open above its input line; none is typed twice.
- The guard also sees whole-project type checks and builds, test lists made by another command, and heavy scripts you name
  in the settings. A project can put its own command in the refusal, and pause its heavy runs with a file.
- A merge lands exactly what its tests ran on. If the branch changes meanwhile, nothing lands and one line says so.
- Browser tests take a place in the machine's queue too.
- A question open on a chat's screen is told to Home's main chat at once; the kit never presses a key there.
- What the kit sends to Slack by itself is at most two plain sentences, and only when you have to do something.
- An idle chat that is closed keeps the timers it brought from an earlier session. If one can't be kept, it stays open.
- `ak load` counts a project's own background services under its tests.
- A red main check is cleared when the same check passes by hand on a newer commit of main.
- With `one_heavy_run = 2`, a project with an `ak slot deadline` may have both places while only runs behind it in the queue wait; a project that waited 30 minutes without a turn still goes first.
- `launch.output_limit` (10000): a worker chat sees a longer shell output shortened to its beginning and end, with its length and the file that holds all of it. Sub-agents and review tickets get diffs whole. 0 turns it off.
- A window pause of over an hour asks worker chats to hand over first; a big chat that did and then stood for an hour goes on as a fresh one instead of paying for its whole context again.
- `ak projects pause NAME --until-window` pauses a project only until the 5-hour usage window resets; the kit then resumes it by itself. A pause somebody set stays.
- The 5-hour brake reckons with what a running chat really uses per hour, measured over the last hour; `ak projects priority NAME first` serves one project before all others.
- `ak slot first --before PROJECT --until ...` lets one project's waiting runs go before another's for a time (a run with `--full-ok` goes first all the same); `ak slot allow project --max-min 20 --until ...` lets all runs of a project up to that length start by day.
- The auto-compact setting says at which size a chat really compacts, about 32k below the set limit.
- Two runs of one project that start in the same moment no longer wait for each other while two may run.
- A chat with a background command or watch of its own still running is not closed for being idle; the ticker's log says so once.
- A worker chat at the usage limit that waits for the reset and goes on by itself is not closed and started again.
- A worker chat that stands still for hours is closed and its ticket queued again; its plugins' servers no longer count as work.
- A paused project (`ak projects pause`) holds back only work: a message or a due timer of its main chat starts that chat again. `ak stop` still holds everything.
- What a sender wrote before its urgent message goes in ahead of it, not after it.
- `ak home times`: a red main check counts as red until its repair is merged; the time from there to the next check of main stands apart as waiting for the night check.
- The guard refuses a delete that Claude Code would stop the chat on (`rm $A/$b`, `$A/{b,c}`, `$A/*`) and names the spelling that passes.
- The safety text of every chat says how to delete without stopping on a question: a literal path or `"${S:?}"`.
- A test run that the short lane stopped as too long keeps its place in the queue until it had one full turn, at most 4 hours and only while its chat is there.
- By day, test files that never ran are no longer refused with the length of another run.
- Test queue: while one run goes at a time, a project that waited 30 minutes without a turn gets the next one, and keeps its place at the waiting limit.
- The memory guard tells a stall of one run to that run's project only, while memory is free, and asks nobody to pause.
- Short test runs wait less: named tests and type checks use the short lane until one run took too long, and are stopped at its limit while nothing shows how long they take.
- A worker that retires within a second of taking its ticket is no longer taken for a crashed one.
- Queued commands keep their `$$` and `$NAME` with newer versions of systemd.

## [0.2.0] - 2026-12-23

First public version: board, dispatch, worktrees, merge gate, guard, cockpit, web page, Home for several
projects, plugins and watchdogs.
