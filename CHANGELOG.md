# Changelog

All notable changes. The format follows [Keep a Changelog](https://keepachangelog.com/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### New
- Heavy tests and builds wait in one queue for the whole machine: one at a time, or two when memory allows, with a
  short lane for quick ones. While you use the computer it can hold itself to one. The guard sends a chat that starts a
  heavy run directly to the queue; heavy work outside it gets the smallest share of the CPU.
- Whole test suites can run once a night; by day a merge runs only the tests of the changed piece and of risky areas.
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
- Queued commands keep their `$$` and `$NAME` with newer versions of systemd.

## [0.2.0] - 2026-12-23

First public version: board, dispatch, worktrees, merge gate, guard, cockpit, web page, Home for several
projects, plugins and watchdogs.
