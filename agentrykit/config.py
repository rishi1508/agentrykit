"""Project config: .agentrykit/config.toml. Schema with defaults + validation, a small TOML writer,
and `ak config get|set|show|keys|validate|path`.

Owner: A. Other modules read config ONLY through `load()` and `Config.get("section.key")`;
every key they may read is in SCHEMA (or ROLE_SCHEMA for `roles.<name>.*`). Need a new key?
Add it here with a default, a help line and a test.
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import util

CONFIG_VERSION = 2       # [kit] config_version this kit writes; bump with a MIGRATIONS step
EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODELS_HINT = ("opus", "sonnet", "haiku")   # any string is accepted (full model ids too)
USER_TYPES = ("solo", "lead", "owner", "member")
STACKS = ("node", "python", "go", "rust", "java", "other")
CORE_ROLES = ("lead", "developer", "reviewer")
OPTIONAL_ROLES = ("assistant", "ops", "qa", "analyst", "support", "growth", "compliance",
                  "explainer", "evangelist")
ALL_ROLES = CORE_ROLES + OPTIONAL_ROLES
APPROVAL_KEYS = ("push", "tag", "deploy", "money", "messages", "settings", "release", "delete_data")


@dataclass(frozen=True)
class Field:
    type: str                      # str | int | float | bool | list | table | strlist (a str or a list of str) | tables
    default: Any
    help: str
    choices: tuple | None = None
    min: float | None = None
    max: float | None = None
    pattern: str | None = None     # regex a str must fully match
    item: Any = None               # type "tables" only (plugin schemas): the sub-schema of each table


AUTOCOMPACT_RE = r"\d+(k|K)?"
HHMM_RANGE_RE = r"([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d|"
MODEL_ALIASES = ("opus", "sonnet", "fable", "haiku", "default")
# An alias (optionally with a context suffix like [1m]) or a full model id such as claude-sonnet-4-5.
MODEL_RE = r"(opus|sonnet|fable|haiku)(\[1m\])?|default|claude-[a-z0-9][a-z0-9.-]*(\[1m\])?"

# Section order here is the order the writer uses.
SCHEMA: dict[str, Field] = {
    # [kit]
    "kit.config_version": Field("int", CONFIG_VERSION, "Format of this file; `ak config migrate` brings an older one up to date "
                                "(never edit by hand)", min=1),
    # [project]
    "project.name": Field("str", "my-project", "Project name, used in chat names and windows (the tmux session is named from the project key); `ak projects rename` changes it everywhere"),
    "project.ticket_key": Field("str", "", "Short key in front of ticket numbers (ACME-12, like Jira); empty = "
                                "from the project name. Tickets keep their number: T-12 and 12 still work here",
                                pattern=r"([A-Z][A-Z0-9]{0,15})?"),
    "project.main_branch": Field("str", "main", "Branch that `ak merge` lands on"),
    "project.owner": Field("str", "the owner", "How prompts refer to the person in charge (a role, never an email)"),
    "project.user_type": Field("str", "solo", "solo = one developer running agents; lead = runs a team; "
                               "owner = non-technical, talks only to the lead/assistant; member = joined an existing setup",
                               choices=USER_TYPES),
    "project.stack": Field("str", "other", "Detected stack; drives the command defaults", choices=STACKS),
    # [commands]
    "commands.gate": Field("str", "", "Must exit 0 for `ak merge` to land; runs under the merge lock (empty = no gate)"),
    "commands.gate_own_turn": Field("bool", False, "The gate command takes the machine's gate slot itself (`ak slot run`) for what it "
                                   "runs here, so ak merge holds none meanwhile: for a gate that mostly runs elsewhere (ak cloud "
                                   "run). Its wait for a slot then counts in commands.gate_timeout_min"),
    "commands.gate_ready": Field("str", "", "Quick check, run in the main checkout before a gate takes the machine's slot: exit 0 = the gate "
                                "could start now; anything else = it waits while others go past it, and the last line it prints is "
                                "shown as the reason in `ak slot status`. Asked about every 15 s, so it must reserve nothing. With it, a gate "
                                "that finds it can't start after all exits 75: it gives the slot back and keeps its place (empty = off)"),
    "commands.gate_timeout_min": Field("int", 60, "Gate is killed and the merge refused after this many minutes", min=1, max=1440),
    "commands.main_check_branch": Field("str", "", "The branch the main check tests, when work collects on another one "
                                        "than project.main_branch, e.g. an integration branch (empty = main)"),
    "commands.night_list_pause": Field("str", "", "While this file exists (path from the project's folder), the project's night list (ak slot night) starts nothing: for a long run of its own that goes first"),
    "commands.night_run": Field("bool", True, "With [home] full_test_hours: the watcher starts the night's full run "
                                "(false = you start it yourself, with `ak slot run`)"),
    "commands.full_tests": Field("list", [], "Commands that run the whole test suite but do not look like it, such as a "
                                 "script's name (part of the command, * allowed): `ak slot run` holds them to "
                                 "[home] full_test_hours"),
    "commands.gate_inputs": Field("list", [], "More files the gate reads (globs, `**` = any folders): a branch changing "
                                  "one lands only with the owner. Added to what the gate and setup commands name "
                                  "(their scripts, package.json and lock files, pyproject.toml, conftest.py, Makefile)"),
    "commands.test": Field("str", "", "Full test command"),
    "commands.targeted_test": Field("str", "", "Run a few tests; {files} is replaced by paths (shown to roles)"),
    "commands.lint": Field("str", "", "Lint command"),
    "commands.build": Field("str", "", "Build command (empty = none)"),
    "commands.worktree_setup": Field("str", "", "Run once in each new worktree (install deps, link caches)"),
    "commands.release": Field("str", "", "Release command. Empty = no role may release; set = lead only, on the owner's word"),
    "commands.deploy": Field("str", "", "Deploy command. Empty = forbidden"),
    "commands.pre_gate_timeout_min": Field("int", 10, "The pre-gate check is killed and the merge refused after this many minutes", min=1, max=1440),
    "commands.pre_gate_wait_gate_min": Field("int", 0, "The pre-gate waits up to this many minutes while a gate is "
                                             "testing, so the two never compete for the CPU (0 = run at once)", min=0, max=1440),
    "commands.pre_gate": Field("str", "", "Fast per-ticket check before the gate; {files} = changed files (empty = targeted_test)"),
    "commands.main_check": Field("str", "", "Full suite run in the background on main after merges land (its own "
                                 "checkout, low priority, never in the gate slot; see main_check_every); red = an urgent post "
                                 "naming the tickets since the last green check and one open \"main check red\" board "
                                 "ticket (developer, P1). Exit codes: 0 = green (or, with main_check_poll, "
                                 "started: the last output line is the handle), 75 = deferred, not started now "
                                 "(e.g. a PROD pipeline is running): nothing recorded, never red, the next trigger "
                                 "tries again; 76 = deferred until main moves (trying this commit again is no use); "
                                 "any other = red (with main_check_poll: a start error, never red); a "
                                 "timeout is never red. Empty = off"),
    "commands.main_check_every": Field("int", 1, "The main check starts once this many merges landed since the "
                                       "last checked commit (1 = after every merge)", min=1, max=100),
    "commands.main_check_timeout_min": Field("int", 0, "The main check is stopped (or, with main_check_poll, given "
                                             "up) after this many minutes, as timed out, not red (0 = "
                                             "commands.gate_timeout_min)", min=0, max=1440),
    "commands.main_check_poll": Field("str", "", "Async main check (e.g. a CI pipeline): main_check then only starts "
                                      "the run and prints a handle (its last output line, e.g. a pipeline id) and "
                                      "exits 0; the watcher runs this every few minutes with {handle} filled in: "
                                      "exit 0 = green, 1 = red, 3 = still running, 75 = deferred (gave the run up "
                                      "for now, e.g. a release needs the CI runner: never red, not recorded as "
                                      "checked, the next trigger tries again), 76 = deferred until main moves (e.g. "
                                      "the pipeline was cancelled), anything else = cannot tell, e.g. the CI server "
                                      "is out of reach (retried, never red; that time does not count towards the "
                                      "timeout). A `commit: <sha>` output line (start or poll) names the commit "
                                      "the run really ran on; its result then names that commit. No second run "
                                      "starts while one is pending. Empty = "
                                      "main_check runs to the end itself"),
    "commands.gate_slim": Field("str", "", "Smaller gate for a change that touches no merge.full_gate_paths file, "
                                "protected file or gate input, e.g. a typecheck of the touched package and the "
                                "affected tests; {files} = changed files (plus, opt-in, the tests naming one: merge.slim_test_dirs). A batch or train runs it only when no "
                                "ticket in it touches one. Empty = every gated merge runs commands.gate. Pair it "
                                "with commands.main_check so the full suite still runs after merges"),
    "commands.gate_rerun": Field("str", "", "Re-runs only the tests a red batch's gate named as failed (pytest's "
                                 "FAILED/ERROR path::name lines), on the same merged tree; {tests} = those test ids. "
                                 "Empty = commands.targeted_test with {files}, when it has {files} (see "
                                 "merge.flake_reruns)"),
    "commands.gate_bisect": Field("str", "", "Opt-in, for a train's bisect: once a train's gate is red, each half "
                                  "runs this instead of the gate; {files} = the tests the red log names as failed "
                                  "(pytest FAILED/ERROR lines, vitest/jest FAIL lines) plus the test files the "
                                  "half's own tickets changed, e.g. `pytest -q {files}`. A red log naming no "
                                  "failed test runs the train's gate in the halves. Empty = halves run the "
                                  "train's gate"),
    "commands.pre_merge": Field("str", "", "Run just before a merge takes the gate slot, e.g. a post to the team "
                                "channel; {ticket} and {branch} are filled in. A failure is logged, it does not block"),
    "commands.gate_verified": Field("str", "", "Set by `ak init` when the gate is not checked (skipped (...)); older inits wrote pass <n>s or fail. The background check's result is in the state dir; `ak doctor` shows it"),
    # [models]
    "models.default": Field("str", "opus", "Model for every role unless the role or ticket overrides it", pattern=MODEL_RE),
    "models.effort": Field("str", "medium", "Reasoning effort for every role unless overridden", choices=EFFORTS),
    "models.clear_ticket_model": Field("str", "sonnet", "Model the lead may set on small, clear, already-planned tickets", pattern=MODEL_RE),
    "models.clear_ticket_effort": Field("str", "high", "Effort for those clear tickets", choices=EFFORTS),
    "models.subagent_model": Field("str", "opus", "Model sub-agents must use", pattern=MODEL_RE),
    "models.subagent_effort": Field("str", "medium", "Effort sub-agents must use", choices=EFFORTS),
    # [roles] -> see ROLE_SCHEMA; the list of enabled roles is the set of [roles.<name>] tables.
    # [limits]
    "limits.max_chats": Field("int", 16, "All chats of this project together, all roles (the machine-wide cap is the registry's [home] max_chats, default 16). A ceiling, not the throttle: usage pacing (capacity.machine_slots to home.pace_target_pct) and machine safety (mem_floor_gb, heavy and browser slots, load-aware waits) decide how many run", min=1, max=64),
    "limits.mem_floor_gb": Field("float", 4.0, "No new chat or heavy job below this much free RAM", min=0, max=1024),
    "limits.heavy_slots": Field("int", 1, "Heavy jobs (tests, builds) that may run at once", min=1, max=32),
    "limits.heavy_max_hold_min": Field("int", 90, "A heavy slot held longer than this is reported", min=1, max=1440),
    "limits.idle_minutes_worker": Field("int", 20, "Retire a worker chat idle this long (0 = never)", min=0),
    "limits.idle_minutes_lead": Field("int", 0, "Retire the lead chat idle this long (0 = never)", min=0),
    "limits.subagents_per_ticket": Field("int", 3, "Sub-agents a worker may start per ticket", min=0, max=50),
    "limits.review_backlog_max": Field("int", 6, "No new ticket for a merging role while this many sit in review (0 = off)", min=0),
    "limits.max_restarts": Field("int", 3, "A ticket requeued this often goes blocked for the lead", min=1, max=100),
    "limits.plugin_cap_bonus_max": Field("int", 0, "Most extra chats a plugin's cap bonus may add, overall and per role (0 = none)", min=0, max=64),
    "limits.attachment_mb": Field("int", 20, "Largest file `ak board attach` takes, in MB (at most 10 files per ticket)", min=1, max=1024),
    "limits.browser_slots": Field("int", 1, "Browser jobs that may run at once (was limits.slots_browser, which nothing read)", min=1, max=16),
    "limits.gate_slots": Field("int", 1, "Merge gates of this project that may run at once. A second one starts only with the heavy-job floor free (limits.mem_floor_gb, or mem_floor_next_gb if higher) and gates on top of the commit the first is testing; it lands right after it, or gates again if that one did not land. [home] max_gates still caps the machine", min=1, max=8),
    "limits.gate_max_hold_min": Field("int", 90, "A gate slot held longer than this is reported and stopped", min=1, max=1440),
    "limits.browser_max_hold_min": Field("int", 45, "A browser slot held longer than this is reported and stopped", min=1, max=1440),
    "limits.emulator_slots": Field("int", 1, "Emulator or device jobs that may run at once", min=1, max=8),
    "limits.emulator_max_hold_min": Field("int", 30, "An emulator slot held longer than this is warned, then stopped", min=1, max=1440),
    "limits.kind_exclusions": Field("list", [], "Slot kinds that never run side by side, as \"a+b\" pairs "
                                    "(e.g. [\"gate+browser\", \"browser+emulator\"]); kinds: gate, heavy, browser, emulator"),
    "limits.mem_floor_kinds": Field("list", ["heavy"], "Slot kinds that wait for limits.mem_floor_gb free RAM"),
    "limits.mem_floor_next_gb": Field("float", 0.0, "Free RAM a floored job needs when another floored job already "
                                      "runs (0 = same as limits.mem_floor_gb)", min=0, max=1024),
    "limits.hold_grace_min": Field("int", 0, "Minutes between the over-hold warning and the stop (0 = stop at once); "
                                   "`ak slot spare <pid>` keeps a job from being stopped", min=0, max=1440),
    "limits.gate_yields_to": Field("list", [], "Slot kinds a waiting gate lets start first while they are queued "
                                   "(e.g. [\"browser\"]: one gate, then the browser queue drains, then the next gate)"),
    "limits.gate_yield_max_min": Field("int", 60, "Longest a gate waits for limits.gate_yields_to jobs to start", min=0, max=1440),
    "limits.slot_port_step": Field("int", 0, "Port offset between slot lanes: a job in slot i gets AK_SLOT_PORT_OFFSET = "
                                   "i x this (with AK_SLOT_KIND, AK_SLOT_INDEX), so parallel browser jobs use their own ports", min=0, max=30000),
    "limits.gate_nice": Field("int", 10, "The gate runs at this nice value with idle-class disk I/O, so the desktop and "
                              "the chats stay responsive (0 = off; 19 = lowest: a gate at 19 waits for every other "
                              "job and can run 2x slower on a busy machine)", min=0, max=19),
    "limits.test_nice": Field("int", 15, "Workers' own test runs yield to gates: the pre-gate runs at this nice value, "
                              "and the targeted test command shown to the roles is prefixed with `nice -n <this>` "
                              "unless it already starts with nice; while a gate runs, workers' own builds and tests are pushed to it "
                              "(0 = off)", min=0, max=19),
    "limits.gate_workers": Field("int", 4, "Most test workers a gate is told to use: the gate command gets "
                                 "AK_GATE_WORKERS = half the cores, at most this, and no more than the free memory "
                                 "holds at limits.gate_worker_gb each (at least 1; 2 when memory is unknown); a gate "
                                 "script reads it, e.g. pytest -n \"${AK_GATE_WORKERS:-2}\"", min=1, max=256),
    "limits.gate_worker_gb": Field("float", 2.0, "Free RAM (GB) each gate test worker needs, for AK_GATE_WORKERS",
                                   min=0.1, max=1024),
    "limits.nice_during_gate": Field("int", 0, "While a gate runs, other slot jobs (heavy, browser, emulator) are pushed to at "
                                     "least this nice value so the gate gets the CPU (0 = off; never lowered back)", min=0, max=19),
    "limits.throughput_cap": Field("bool", True, "Start no more gated chats than the gate can merge (from its merge rate)"),
    "limits.gate_merges_per_hour": Field("float", 0.0, "Merges the gate lands per hour, for throughput_cap "
                                         "(0 = measured from recent merges)", min=0),
    # [budget]
    "budget.pace_target_pct": Field("int", 80, "Aim to use at most this % of each usage window", min=1, max=100),
    "budget.daily_usd_max": Field("float", 0.0, "Opt-in hard stop: no new chats once today's estimated spend reaches this many USD "
                                  "(running chats finish; 0 = no cap, the default)", min=0),
    "budget.start_tokens_max": Field("int", 40000, "Max estimated context of a worker's first call (doctor fails above)", min=1000),
    "budget.after_brief_tokens_max": Field("int", 55000, "Max context after reading ticket + brief", min=1000),
    "budget.role_template_tokens_max": Field("int", 1000, "Max size of one role template", min=100),
    "budget.brief_tokens_max": Field("int", 2000, "Max size of one role brief", min=100),
    "budget.rules_tokens_max": Field("int", 1500, "Max size of rules.md", min=100),
    "budget.imported_brief_tokens_max": Field("int", 0, "Imported role briefs (ak roles import) above this many tokens "
                                              "get a doctor warning, never a failure (0 = no limit)", min=0),
    "budget.claude_floor_tokens": Field("int", 15000, "Claude Code's own start floor (system prompt + tools; "
                                        "measured ~13k first call with the kit's lean tools + margin), used by doctor's estimate; "
                                        "re-measure with `ak doctor --probe`", min=0),
    # [capacity] (where the login's usage comes from when no plugin answers)
    "capacity.usage_command": Field("str", "", "Command printing usage JSON {windows: [{name, used_pct, resets_at, "
                                    "burn_pct_per_h}]} (empty = none)"),
    "capacity.window_tokens": Field("table", {}, "Tokens one usage window holds, {\"5h\" = n, \"7d\" = n}, "
                                    "to estimate usage from transcripts (empty = no estimate)"),
    # [approvals] true = needs the human's explicit word
    **{f"approvals.{k}": Field("bool", True, f"Needs the owner's explicit OK: {k.replace('_', ' ')}")
       for k in APPROVAL_KEYS},
    # [lead]
    "lead.mode": Field("str", "chat", "chat = a lead chat triages and reviews; none = you review with `ak board list --status review`",
                       choices=("chat", "none")),
    "lead.notify": Field("str", "auto", "How the watcher reaches the top chat: auto = its tmux pane, else <state>/watch/outbox.md; "
                         "tmux = lead.tmux_target; command = lead.command; outbox = file only", choices=("auto", "tmux", "command", "outbox")),
    "lead.tmux_target": Field("str", "", "tmux pane for lead.notify = tmux (empty = the cockpit's top pane)"),
    "lead.command": Field("str", "", "Shell command for lead.notify = command; {line} is the message (a command you must approve once with `ak trust`)"),
    "lead.digest_minutes": Field("int", 15, "Wake the lead at most once per this window", min=1, max=1440),
    "lead.idle_close_min": Field("int", 20, "The machine ticker closes an idle top chat after this many minutes "
                                 "(no transcript bytes, board notes, waiting messages or workers; 0 = never)", min=0, max=1440),
    # [claude]
    "claude.config_dir": Field("str", "", "The Claude config dir the agents' chats run on, e.g. ~/.claude; `ak setup` asks and "
                               "writes it to your profile (empty = no chat starts: the kit never picks a login by itself)",
                               pattern=r"([~/].*)?"),
    # [usage] the background usage reader (agentrykit/usagewatch.py)
    "usage.read_every_min": Field("int", 12, "Re-read /usage (5 hours + week, with resets) this often, from the "
                                  "watcher and Home's ticker (0 = off: only the Status tab reads)",
                                  min=0, max=1440),
    "usage.retry_min": Field("int", 15, "After a failed or refused read (busy page, no %), try again no "
                                        "sooner than this", min=1, max=1440),
    "usage.stale_min": Field("int", 30, "A reading older than this is marked stale on the Status tab and the bar, and is "
                                        "read again before anything is decided on it", min=1, max=1440),
    "usage.all_busy_pct": Field("int", 80, "Tell the top chat once when the login is at or over this % of its 5 "
                                           "hours, and once when it is back under (0 = off)", min=0, max=100),
    "usage.room_hold_min": Field("int", 5, "After that, 'has room again' is told only once the "
                                           "drop has held this many minutes, or a 5-hour window reset passed (0 = at once)",
                                 min=0, max=120),
    # [dispatch]
    "dispatch.priority_hold_min": Field("int", 10, "A higher-priority ticket blocked for a moment (waiting for a web sign-in, or its previous chat still closing) keeps its slot from lower-priority tickets for this many minutes after it was queued (0 = off)", min=0, max=240),
    "dispatch.browser_signins": Field("list", [], "Web sign-ins this project's --wait-browser tickets need (e.g. [\"hub\", \"aws-sso\"]): one not live holds the ticket and DMs the owner once; record one with `ak dispatch --signin SITE` (aws-sso is read from ~/.aws/sso/cache)"),
    "dispatch.max_5h_pct": Field("int", 90, "No new chat while the login is at or over this % of its 5-hour window", min=1, max=100),
    # [schedule]
    "schedule.timezone": Field("str", "UTC", "IANA timezone for reports and quiet hours"),
    "schedule.quiet_hours": Field("str", "22:00-07:00", "No alerts to the owner in this window, HH:MM-HH:MM (empty = none)",
                                  pattern=HHMM_RANGE_RE),
    # [report]
    "report.style": Field("str", "plain", "plain = short sentences, no jargon; short = terse bullets; detailed = full",
                          choices=("plain", "short", "detailed")),
    "report.daily_cost_line": Field("bool", True, "Post one $/merge and $/ticket line a day"),
    # [cloud]
    "cloud.enabled": Field("bool", False, "`ak cloud run <job>` may send the committed code of this project to one of Claude's own "
                           "cloud machines and run the jobs of .agentrykit/cloud.toml there. Off = it always answers 75: run it here"),
    "cloud.github_owners": Field("list", [], "GitHub accounts whose code may go there. Every git remote of the repository must be "
                                 "github.com/<one of them>; any other git host is always refused, and none too unless cloud.own_root fits"),
    "cloud.own_root": Field("str", "", "For a repository without any git remote: the full id of its first commit "
                            "(`git rev-list --max-parents=0 HEAD`). Its code may go there only when its whole history grew from that "
                            "one commit; with a remote this is not looked at (empty = no remote is refused)",
                            pattern=r"([0-9a-f]{40})?"),
    "cloud.max_runs": Field("int", 2, "Cloud runs of this project at once", min=1, max=10),
    "cloud.max_week_pct": Field("int", 85, "No cloud run once the login's weekly limit is this used: a cloud run uses the same limits",
                                min=1, max=100),
    "cloud.max_five_pct": Field("int", 85, "The same for the 5-hour limit", min=1, max=100),
    # [merge]
    "merge.push": Field("bool", False, "Push main after a merge (also needs approvals.push = false)"),
    "merge.remote": Field("str", "origin", "Remote for merge.push, for the ticket branch in PR mode, and the shared "
                          "remote that `ak merge --sync-remote` and merge.auto_accept_remote compare main with"),
    "merge.auto_accept_remote": Field("bool", True, "Accept main by itself when it moved only by a sync from "
                                      "merge.remote: a fast-forward, every commit already on the remote, none by the "
                                      "local git user that no gate tested, no protected path. Logged (main_synced) "
                                      "and shown under \"Accepted for you\"; off = the owner accepts every move"),
    "merge.mode": Field("str", "local", "local = fast-forward main after the gate; pr = push the ticket branch and "
                        "open a GitHub PR with gh instead (needs approvals.push = false)", choices=("local", "pr")),
    "merge.train_max": Field("int", 8, "Most tickets one `ak merge --train` takes (more is refused)", min=1, max=64),
    "merge.bisect": Field("bool", True, "When a train's gate fails, bisect to find the ticket that broke it and land the rest"),
    "merge.flake_reruns": Field("int", 1, "On a red train or batch, re-run only the failed tests (at most 5, by "
                                "commands.gate_rerun) this many times on the same merged tree first: every run green "
                                "= a flake, the set lands and the flake goes on a \"flaky test\" board ticket "
                                "(developer, P2); red again = bisect as before. 0 = bisect at once", min=0, max=3),
    "merge.batch": Field("bool", True, "When ak merge gets the gate slot, it also takes the other ak merge waiters of "
                         "this project queued behind it and gates them together as a train (bisect on red); each "
                         "waiter exits with its own ticket's result"),
    "merge.batch_max": Field("int", 0, "Most tickets in one such batch, the slot holder's own included; 0 = no "
                             "cap, every queued merge (1 = no batching)", min=0, max=64),
    "merge.timeout_cooloff_min": Field("int", 30, "A ticket whose gate timed out stays out of other tickets' "
                                       "batches this long, and its own merge gates it alone meanwhile (0 = off)",
                                       min=0, max=1440),
    "merge.fast_lane_paths": Field("list", ["docs/**", "*.md"], "A branch whose every changed file matches these "
                                   "globs (`**` = any folders, `*` stays in one name, so *.md is the top folder only) "
                                   "lands without the gate and without queueing behind gate runs; still rebased, "
                                   "conflict- and owner-checked; protected files and gate inputs never take it. "
                                   "Add e.g. evals/**; [] turns it off"),
    "merge.full_gate_paths": Field("list", ["**/migrations/**", "**/schema*", "**/auth/**", "**/permissions/**",
                                            "**/terraform/**", "**/infra/**", "**/*.tf"],
                                   "Risky paths: a merge changing one runs the full commands.gate even when "
                                   "commands.gate_slim is set (same globs as fast_lane_paths; protected files and "
                                   "gate inputs always count). Add the project's shared libraries"),
    "merge.area_tests": Field("list", [], "With [home] full_test_hours: the own tests of a risky area, as \"glob => test "
                              "glob\" (more test globs after commas). A change on merge.full_gate_paths whose files all "
                              "match one runs commands.gate_slim plus these tests instead of the full gate"),
    "merge.slim_test_dirs": Field("list", [], "Opt-in: commands.gate_slim's {files} also names the tracked files "
                                  "under these folders (e.g. [\"tests\"]) whose text contains a changed file's "
                                  "path as a string (grep -lF) or import a changed Python module (src/a/b.py: a.b), so the "
                                  "tests that name or import a changed file run too. [] = off"),
    "merge.slim_test_cap": Field("int", 30, "With merge.slim_test_dirs: a changed path named by more than this many "
                                 "files adds none of them (too common to pick tests by)", min=0, max=10000),
    "merge.rebase_retries": Field("int", 2, "If main moves while the gate runs, rebase and gate again this many "
                                  "times. A move whose commits touch only fast-lane paths or none of the ticket's "
                                  "(train's) files lands on the green run without another; one that touches them re-runs only "
                                  "the tests of what landed (commands.gate_slim on its paths, else the tests naming "
                                  "them), a full gate only for a risky path",
                                  min=0, max=10),
    # [launch]
    "launch.permission_mode": Field("str", "bypass-with-guard",
                                    "bypass-with-guard = unattended, guard hook required; acceptEdits = safer, may stall on prompts",
                                    choices=("bypass-with-guard", "acceptEdits", "default")),
    "launch.strict_mcp": Field("bool", True, "A role with connectors = false gets only its own MCP servers "
                               "(--strict-mcp-config); the role's servers always load"),
    "launch.output_limit": Field("int", 10000, "Worker chats see a shell output longer than this many characters "
                                 "shortened: its beginning and end, and where the full text lies. Diffs stay whole for "
                                 "sub-agents and review tickets. 0 = never shortened", min=0),
    "launch.slash_commands": Field("bool", True, "Slash commands and the skills list in every chat (~4k tokens of context); "
                                   "false = off for all, or roles.<r>.slash_commands = false for one role"),
    "launch.chrome_roles": Field("list", [], "No longer used: no chat starts with --chrome; browser work goes through "
                                 "Ardia. Kept so configs that still list it stay valid"),
    "launch.setting_sources": Field("str", "project", "Settings sources for worker chats (project = no personal memory). "
                                    "Without \"project\" (e.g. user,local) every chat, top and 47 mode too, skips the "
                                    "repo's .claude/settings.json: for a repo whose file is not for the dev chats"),
    "launch.worker_plugins_off": Field("list", [], "Claude Code plugins left out of worker chats, e.g. "
                                       "[\"vercel@claude-plugins-official\"]: each one's skills and start text take "
                                       "room in every chat. Your own settings and other chats keep them"),
    "launch.mode47": Field("bool", False, "47 mode: no guardrails. Every chat gets all tools, your own settings, "
                           "connectors, no sandbox, no idle close, and the guard allows everything. "
                           "The assistant or lead chat meets no kit blocker: every owner verb is theirs (ak answer, "
                           "review, merge --accept-main/--train, trust, strict, any setting or profile key, approvals "
                           "included), each use logged; workers and reviewers keep every limit. Turning 47 mode off "
                           "is allowed; only the owner turns it on, in their own terminal (also: `ak --47` "
                           "for one run, `ak profile set launch.mode47 true` for every project)"),
    "launch.tools": Field("str", "Bash,Read,Edit,Write,Glob,Grep,Agent,ToolSearch,WebFetch,WebSearch,TodoWrite",
                          "Tools a chat gets, comma-separated (all = Claude's full set); roles.<r>.tools overrides"),
    "launch.auto_grant_tools": Field("list", [], "Tools a worker gets at once when it asks (`ak tools ask`); others wait for "
                                     "the lead. [\"*\"] = any"),
    "launch.sandbox": Field("str", "auto",
                            "auto = run each chat's shell commands in Claude Code's OS sandbox wherever it works "
                            "(bubblewrap on Linux, Seatbelt on macOS): no reads of the owner's state or credentials, "
                            "writes only to its own worktree, its git branch and the kit's state; worktree = always, "
                            "a chat refuses to start without it; off = the guard hook only",
                            choices=("auto", "worktree", "off")),
    "launch.sandbox_domains": Field("list", [], "With the sandbox on: the only domains shell commands may reach "
                                    "(e.g. [\"github.com\", \"pypi.org\"]); empty = Claude Code's own network rules"),
    "launch.pretrust": Field("bool", True, "Mark the project trusted in the config dir's .claude.json so a chat never stops on the trust prompt"),
    "launch.headless": Field("bool", False, "Run worker chats without tmux (claude -p, output in the state dir's logs/workers; ak attach follows one); also on with ak up --headless or when tmux is missing"),
    "launch.resume_chats": Field("bool", True, "A solo role keeps one chat, and a requeued ticket's worker resumes its old chat; one that can't be resumed starts fresh and is told where the old transcript is"),
    # [guard]
    "guard.extra_deny": Field("list", [], "Extra regexes the guard hook denies"),
    "guard.trusted_roles": Field("list", ["assistant", "lead"], "Roles the guard holds only to its hard blocks: push, tag, "
                                 "release, deploy, money and messages approvals; main moved outside ak merge; rm -r of /, "
                                 "~, the repo or a checkout; secrets (docs/SAFETY.md)"),
    "guard.edit_kit_roles": Field("list", ["assistant", "lead"], "Roles whose chats may edit the kit's own code, the guard "
                                  "and .agentrykit/config.toml (a worker may still edit them inside its own AgentryKit worktree)"),
    "guard.force_push_refs": Field("list", [], "Scratch branches a chat may force-push or delete (git push --force, "
                                   "--force-with-lease, +ref, --delete, :ref), even in 47 mode; short names or "
                                   "refs/heads/<name>, globs ok (e.g. [\"main-check\"]). Every other force push "
                                   "is blocked: it can destroy merged work on a shared branch"),
    "guard.lead_releases": Field("bool", False, "A worker chat (any role but guard.trusted_roles and the main chat) may push only main and may not start, retry, play or cancel CI pipelines or jobs (glab, gh, the GitLab/GitHub API, CI connector tools), even in 47 mode; each attempt is logged (guard.release_blocked) and told to the top chat. For projects whose rules keep releases for the lead"),
    "guard.heavy_queue": Field("bool", True, "Refuse a heavy test or build run (guard.heavy_words) that a chat starts outside ak slot run, with the corrected line to copy, even in 47 mode. A few named test files, --help/--list and jobs already inside a slot or the gate pass"),
    "guard.heavy_words": Field("list", ["vitest", "gradle", "playwright", "pytest"], "The programs guard.heavy_queue counts as heavy, also through npm/pnpm/yarn scripts, npx and python -m; another name (e.g. \"jest\") is heavy unless it names a few test files. \"vite\" means vite build only; \"tsc\" any check of a whole project; \"blender\" a run with -b; a script of your own goes by its file name (\"render.py\")"),
    "guard.pause_file": Field("str", "", "While this file exists (path from the project's folder), guard.heavy_queue also refuses heavy runs that name only a few files: the project's own pause"),
    "guard.heavy_hint": Field("str", "", "The command chats of this project use for a heavy run, e.g. your own wrapper round ak slot run; guard.heavy_queue's refusal then names it instead of the corrected line"),
    "guard.extra_allow_paths": Field("list", [], "Extra folders a chat may write to outside its worktree (a leading ~ is expanded)"),
    # [channel]
    "channel.enabled": Field("bool", False, "Team message log with @mentions (ak channel, the cockpit's m key): "
                             "posting, and a post that @mentions a role wakes the top chat through the watcher's digest"),
    # [mcp]
    "worktree.dir": Field("str", "", "Where worktrees go (empty = <repo>/../<repo name>-wt)"),
    "worktree.prune_idle_hours": Field("int", 24, "`ak wt prune` removes worktrees idle this long", min=1),

    "watch.tick_seconds": Field("int", 60, "How often the watcher runs its duties", min=5, max=3600),
    "watch.no_merge_hours": Field("int", 6, "Alert when nothing merged for this long while tickets wait", min=1),
    "watch.plugin_duties": Field("bool", True, "Run installed plugins' background duties from the watcher"),
    "watch.housekeeping": Field("bool", True, "Once an hour the watcher archives old done tickets and prunes merged, idle worktrees"),
    "watch.stuck_prompts": Field("bool", True, "Tell the lead once when a chat has waited 10 minutes at any prompt"),
    "watch.idle_nudge": Field("bool", True, "Type one nudge into an idle worker pane whose ticket is silent for watch.stalled_minutes (at most once an hour per ticket)"),
    "watch.gate_fail_streak": Field("int", 2, "Alert when the gate is red this many times in a row", min=1),
    "watch.daily_line_hour": Field("int", 9, "Hour of day (0-23, local) after which the watcher posts the one-line spend summary once a day (-1 = never)", min=-1, max=23),
    "watch.dispatch": Field("bool", True, "The watcher dispatches queued tickets each tick (false = only `ak dispatch` does)"),
    "watch.quiet_gap_s": Field("float", 3.0, "Seconds between the two looks that must both find a chat's input line empty before the kit types into it (AGENTRYKIT_QUIET_GAP wins if set; Home uses 0.3)", min=0, max=60),
    "watch.owner_quiet_s": Field("int", 20, "Seconds with no key from a tmux client looking at a chat pane before the kit types a message into it (else it waits for a later tick; 0 = do not check). The input line must also be empty on two looks AGENTRYKIT_QUIET_GAP (3) s apart, and Enter goes only when the line holds exactly the kit's text", min=0),
    "watch.stalled_minutes": Field("int", 30, "A worker with no board update for this long counts as stalled", min=1),

    "watchdogs.enabled": Field("bool", True, "Run the watchdogs below from the watcher (false = none; each also has its own switch)"),
    "watchdogs.mem_enabled": Field("bool", True, "Memory and disk guard: post when free RAM, memory pressure or free disk is low"),
    "watchdogs.mem_every_sec": Field("int", 20, "Memory guard: seconds between checks", min=5, max=3600),
    "watchdogs.mem_warn_gb": Field("float", 8.0, "Memory guard: warn when available RAM stays under this (2 readings in a row)", min=0, max=1024),
    "watchdogs.mem_crit_gb": Field("float", 5.0, "Memory guard: CRITICAL post under this much available RAM", min=0, max=1024),
    "watchdogs.mem_early_gb": Field("float", 4.0, "Memory guard: under this much available RAM, one line to the top chat of the project whose chat uses the most, naming its program (0 = off)", min=0, max=1024),
    "watchdogs.mem_early_repost_min": Field("int", 15, "Memory guard: minutes before that line is said again (sooner when another GB is gone)", min=1),
    "watchdogs.mem_psi_some": Field("int", 30, "Memory guard: post when tasks stalled on memory this % of the last 10 s (PSI some)", min=1, max=100),
    "watchdogs.mem_psi_full": Field("int", 5, "Memory guard: post when everything stalled on memory this % of the last 10 s (PSI full)", min=1, max=100),
    "watchdogs.mem_repost_min": Field("int", 10, "Memory guard: minutes before the same alarm is posted again", min=1),
    "watchdogs.mem_warn_repost_min": Field("int", 30, "Memory guard: minutes before the low-RAM warning is posted again", min=1),
    "watchdogs.mem_recover_min": Field("int", 5, "Memory guard: minutes a GB above the warning line, with no pressure, before \"back to normal\"", min=0),
    "watchdogs.disk_path": Field("str", "/", "Disk guard: the filesystem to watch"),
    "watchdogs.disk_warn_gb": Field("int", 25, "Disk guard: warn under this many GB free", min=0),
    "watchdogs.disk_crit_gb": Field("int", 8, "Disk guard: CRITICAL post under this many GB free", min=0),
    "watchdogs.tmp_clean": Field("bool", True, "Disk guard: under disk_warn_gb, remove finished chats' temp folders (/tmp/claude-<uid>/s/<id>/: idle, unused, no git, in no open ticket)"),
    "watchdogs.tmp_clean_idle_h": Field("int", 24, "Disk guard: a chat temp folder is removed only when nothing in it changed for this many hours", min=1),
    "watchdogs.tmp_clean_keep": Field("list", [], "Disk guard: chat temp folders never removed (full paths)"),
    "watchdogs.renderer_enabled": Field("bool", True, "Renderer guard: stop a test browser process that grows past renderer_gb"),
    "watchdogs.renderer_every_sec": Field("int", 60, "Renderer guard: seconds between checks", min=5, max=3600),
    "watchdogs.renderer_gb": Field("float", 6.0, "Renderer guard: RSS limit of one guarded process (GB)", min=0.5, max=1024),
    "watchdogs.renderer_exe_dirs": Field("list", ["ms-playwright"], "Renderer guard: only binaries with one of these folder names in their path (never your own browser)"),
    "watchdogs.renderer_live_after": Field("int", 0, "Renderer guard: dry (log only) until this unix time; 0 = always dry", min=0),
    "watchdogs.renderer_term_wait_sec": Field("int", 10, "Renderer guard: seconds between TERM and KILL", min=1, max=120),
    "watchdogs.site_urls": Field("list", [], "Site watch: URLs that must answer 200; \"<url> :: <text>\" also needs the text, \"<url> :: json:version\" a JSON version (empty = off)"),
    "watchdogs.site_every_min": Field("int", 5, "Site watch: minutes between checks", min=1),
    "watchdogs.site_retry_sec": Field("int", 20, "Site watch: a failure is checked again after this many seconds", min=0, max=600),
    "watchdogs.site_repost_min": Field("int", 120, "Site watch: minutes before the same failure is posted again", min=1),
    "watchdogs.recover_enabled": Field("bool", False, "Crash recovery: when no claude process runs at all, start the team once per boot"),
    "watchdogs.recover_every_min": Field("int", 3, "Crash recovery: minutes between checks", min=1),
    "watchdogs.recover_command": Field("str", "", "Crash recovery: the start command (empty = ak up)"),
    "watchdogs.recover_after_command": Field("str", "", "Crash recovery: a command run after the start (empty = none)"),
    "watchdogs.recover_settle_sec": Field("int", 20, "Crash recovery: seconds between the start and the after command", min=0, max=600),
    "watchdogs.recover_tries": Field("int", 3, "Crash recovery: tries per boot", min=1, max=20),
    "watchdogs.recover_gap_min": Field("int", 9, "Crash recovery: minutes between tries", min=1),
    "watchdogs.idle_enabled": Field("bool", True, "Idle watch: post to the lead when work is stuck (queue, no merge, failed gate, idle role)"),
    "watchdogs.idle_every_min": Field("int", 5, "Idle watch: minutes between checks", min=1),
    "watchdogs.idle_queue_wait_min": Field("int", 30, "Idle watch: a slot queue's oldest job waiting this long", min=1),
    "watchdogs.idle_hold_min": Field("int", 45, "Idle watch: ... while the slot's holder has held it this long (or nobody holds it)", min=1),
    "watchdogs.idle_no_merge_hours": Field("float", 2.0, "Idle watch: no merge this long while developer tickets are in progress or review", min=0.1),
    "watchdogs.idle_gate_fail_min": Field("int", 10, "Idle watch: a failed gate nobody re-ran for this long", min=1),
    "watchdogs.idle_gate_fail_max_hours": Field("float", 6.0, "Idle watch: ... and no older than this", min=0.1),
    "watchdogs.idle_under_min": Field("int", 15, "Idle watch: a role with queued tickets, below its cap and not started, this long", min=1),
    "watchdogs.idle_under_progress_min": Field("int", 60, "Idle watch: a role whose ticket reached review or done this recently is not reported as idle", min=1),
    "watchdogs.idle_roles_skip": Field("list", ["assistant", "lead"], "Idle watch: roles never reported as idle"),
    "watchdogs.idle_repost_min": Field("int", 60, "Idle watch: minutes before the same condition is posted again", min=1),
    "watchdogs.browser_wait_min": Field("int", 30, "No longer used: the browser-pairing wait and its idle watch post are gone; browser work goes through Ardia. Kept so configs that still set it stay valid", min=1),
    "watchdogs.usage_enabled": Field("bool", True, "Usage history: append the login's usage windows to a log"),
    "watchdogs.usage_every_min": Field("int", 10, "Usage history: minutes between rows", min=1),
    "reap.enabled": Field("bool", False, "The watcher closes idle worker chats (requeuing their tickets) and kills orphaned heavy-queue jobs"),
    "reap.every_seconds": Field("int", 120, "How often the watcher reaps", min=30, max=3600),
    "reap.done_minutes": Field("int", 5, "Close a chat whose ticket is no longer in progress after this many idle minutes", min=1),
    "reap.untasked_minutes": Field("int", 60, "Close a chat with no ticket after this many idle minutes (never while its window is on screen)", min=1),
    "reap.busy_minutes": Field("int", 120, "Close a chat whose ticket is in progress after this many idle minutes (waiting on a background job)", min=1),
    "reap.busy_lowmem_minutes": Field("int", 15, "... or after this many when free memory is low", min=1),
    "reap.lowmem_margin_gb": Field("float", 2.0, "Memory is low below limits.mem_floor_gb plus this many GB", min=0),
    "reap.queue_files": Field("list", [], "Extra heavy-queue files (one pid per line) besides the kit's slots; a chat waiting in them is never closed"),
    "reap.hold_files": Field("list", [], "Files holding the pid that has the heavy slot (one pid per file)"),
    "reap.lost_file": Field("str", "", "File listing Claude config dirs whose chats were lost; their queued jobs are killed (empty = none)"),
    "reap.spare_file": Field("str", "", "File naming jobs never to kill: a shell line L=\"T-1 T-2\" or one id/pid per line (empty = none)"),
    "reap.spare_regex": Field("str", "merge-to-main|gate|release-attest", "Queued jobs whose command matches this are never orphan-killed"),
    "reap.id_env": Field("str", "E2E_NAME", "Environment variable whose value names a job's ticket"),

    "sweep.enabled": Field("bool", False, "The watcher moves tickets by evidence (commit on main -> review, live tag -> done) and reports board drift to the top chat"),
    "sweep.every_minutes": Field("int", 10, "How often the watcher sweeps the board", min=1, max=1440),
    "sweep.tag_glob": Field("str", "v*", "Release tags the sweep looks at (git tag --list pattern)"),
    "sweep.live_file": Field("str", "", "File holding the tag that is live in the store (empty = <state>/live-version; `ak sweep --live TAG` writes it)"),
    "sweep.title_version_regex": Field("str", r"\b(\d+)\.(\d+)\.(\d+)\b", "A release named in a ticket title (three groups); older than live = drift"),
    "sweep.hold_regex": Field("str", r"keyboard|\blag\b|touch|scroll|reload|swipe|long-press|tap target|on (his|her|their|the owner's) phone|device",
                              "Titles that need a check on a real device: shipped live stays in review"),
    "sweep.hold_note": Field("str", "waiting for the owner's phone check", "The note a held ticket gets"),
    "sweep.live_label": Field("str", "live", "Wording after the tag in the done note, e.g. live on Play"),
    "sweep.skip_categories": Field("list", ["release"], "Ticket categories the sweep never moves"),
    "sweep.stale_hours": Field("float", 3.0, "Report an in-progress ticket with no update for this long", min=0),
    "sweep.review_hours": Field("float", 24.0, "Report a review ticket this old with no commit on main", min=0),

    "tokens.prices": Field("table", {}, "USD per million tokens, {model = [in, cache_read, cache_write, out]} (empty = built-in)"),

    "init.verify_timeout_min": Field("int", 10, "`ak init` runs the gate once; give up after this many minutes", min=1, max=240),

    "board.shared": Field("str", "none", "none = this machine only; github = mirror tickets to GitHub Issues "
                          "with `ak board sync` (needs gh)", choices=("none", "github")),
    "board.github_repo": Field("str", "", "owner/name of the Issues board (empty = gh's default for this repo)",
                               pattern=r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+|"),
    "board.import_authors": Field("list", [], "GitHub logins whose issues `ak board sync` reads besides your own; "
                                  "an issue filed on GitHub still waits for the owner's OK (empty = only yours)"),
    "board.post_details": Field("bool", False, "Also post scope, details, the checkpoint and the owner to the issue "
                                "(false = title, status, role and priority only)"),
    "board.sync_minutes": Field("int", 0, "The watcher syncs the shared board this often (0 = only `ak board sync`)",
                                min=0, max=1440),

    "mcp.default": Field("list", [], "MCP servers every role gets (names from .agentrykit/mcp.json)"),
    # [system] (written by init, informational)
    "system.os": Field("str", "", "Detected OS (linux/macos)"),
    "system.cores": Field("int", 0, "Detected CPU cores", min=0),
    "system.ram_gb": Field("float", 0.0, "Detected RAM", min=0),
}

ROLE_SCHEMA: dict[str, Field] = {
    "kind": Field("str", "team", "solo = one long-lived chat; team = a fresh chat per ticket", choices=("solo", "team")),
    "model": Field("str", "", "Model (empty = models.default)", pattern=MODEL_RE + "|"),
    "effort": Field("str", "", "Effort (empty = models.effort)", choices=("",) + EFFORTS),
    "cap": Field("int", 1, "Max chats of this role at once", min=0, max=64),
    "autocompact": Field("str", "150k", "Auto-compact limit. The chat compacts about 32k earlier: 150k at 118k, 230k at 198k, 300k at 268k (allowed: 100k to 400k)", pattern=AUTOCOMPACT_RE),
    "mcp": Field("list", [], "Extra MCP servers for this role (on top of mcp.default)"),
    "skills": Field("list", [], "Skills this role uses (slash commands stay on for it whatever launch.slash_commands says)"),
    "slash_commands": Field("bool", True, "Slash commands and the skills list in this role's chats (false = off, ~4k tokens saved)"),
    "merges": Field("bool", False, "Lands its own work with `ak merge` (counts toward the review backlog rule)"),
    "tools": Field("strlist", "", "Tools for this role, comma-separated or a list (empty = launch.tools)"),
    "connectors": Field("bool", True, "The login's claude.ai connectors (Slack, Gmail, Calendar, Drive, Docs) "
                        "reach this role's chats; false = only its own MCP servers. Sending through them stays an "
                        "owner approval (approvals.messages)"),
}

# Keys a person's profile (~/.config/agentrykit/profile.toml) may hold: preferences, never project facts.
PROFILE_KEYS = (
    "project.owner", "project.user_type",
    "models.*", "approvals.*", "report.*", "budget.pace_target_pct",
    "schedule.quiet_hours", "claude.config_dir", "lead.mode", "lead.digest_minutes",
    "launch.permission_mode", "launch.strict_mcp", "launch.setting_sources", "launch.mode47",
    "roles.enabled",            # profile-only: the roles this person usually wants
    "kit.addon",                # profile-only: PROFILE_ONLY
)
# Machine-wide settings a project's config can't hold.
PROFILE_ONLY = {
    "kit.addon": Field("str", "", "A folder of yours (mode 700) whose modules this kit loads before its own "
                       "(agentrykit/logins.py; empty = none)", pattern=r"([~/].*)?"),
}


def is_profile_key(key: str) -> bool:
    return any(key == k or (k.endswith(".*") and key.startswith(k[:-1])) for k in PROFILE_KEYS)


ROLE_DEFAULTS: dict[str, dict[str, Any]] = {
    "lead": {"kind": "solo", "autocompact": "300k"},
    "assistant": {"kind": "solo", "autocompact": "300k"},
    "developer": {"cap": 2, "merges": True},
}

SECTION_HELP = {
    "kit": "The file's format version (written by `ak init` and `ak config migrate`)",
    "project": "Who and what",
    "commands": "Commands the kit runs. Empty = not available.",
    "usage": "How often the login's usage limits are read again",
    "dispatch": "When a queued ticket's chat may start",
    "models": "Model + effort defaults (a ticket's model overrides its role's)",
    "roles": "One table per enabled role",
    "limits": "Machine limits (set from your cores/RAM by `ak init`)",
    "budget": "Token budget; `ak doctor` enforces it",
    "capacity": "Where the login's usage comes from when no plugin reports it (the machine budget)",
    "approvals": "true = needs the owner's explicit OK",
    "lead": "The top chat (the assistant, or the lead): notify and digest",
    "claude": "The Claude login the chats run on",
    "schedule": "Time zone and quiet hours",
    "report": "How reports read",
    "cloud": "Heavy test jobs on Claude's cloud machines (ak cloud run)",
    "merge": "`ak merge` behaviour",
    "launch": "How chats start",
    "guard": "The PreToolUse guard hook",
    "channel": "The team's message log (ak channel; the cockpit's m key; the web page's /c/<project>)",
    "worktree": "Git worktrees, one per ticket",
    "watch": "The one watcher process",
    "watchdogs": "Memory and disk guard, renderer guard, site watch, crash recovery, idle watch, usage history",
    "reap": "Closing idle worker chats and orphaned queued jobs (ak reap)",
    "sweep": "Evidence-based board moves and the drift report (ak sweep)",
    "tokens": "Cost estimates for `ak tokens`",
    "init": "`ak init` behaviour",
    "board": "Optional shared board for a team",
    "mcp": "MCP servers",
    "system": "Detected by `ak init` (informational)",
}


def _addon_keys() -> None:
    """The keys an add-on brings (logins.config_keys), each at the end of its section; a new section after the one it
    names, else last."""
    global PROFILE_KEYS
    from . import logins
    fields, titles, prof, places = logins.config_keys()
    for key, f in fields.items():
        sec = key.split(".")[0]
        at = [i for s in (sec, places.get(sec)) if s for i, k in enumerate(SCHEMA) if k.startswith(s + ".")
              and (s == sec or not any(x.startswith(sec + ".") for x in SCHEMA))]
        after = max(at, default=len(SCHEMA) - 1)
        rows = list(SCHEMA.items())
        rows.insert(after + 1, (key, f))
        SCHEMA.clear()
        SCHEMA.update(rows)
    SECTION_HELP.update({k: v for k, v in titles.items() if k not in SECTION_HELP})
    PROFILE_KEYS += prof


_addon_keys()


class ConfigError(Exception):
    """`path` and `line` are set when a config file does not parse (the one config-error path)."""

    def __init__(self, msg: str = "", path: Path | None = None, line: int | None = None):
        super().__init__(msg)
        self.path = path
        self.line = line


CONFIG_FIX = "Fix that line and run the command again (`ak config validate` checks the file)."


_PARSED: dict[str, tuple[str, dict]] = {}      # path -> its text and what that parsed to: the ticker asks each pass


def parse_file(path: str | Path) -> dict:
    """Read one TOML file. A file that does not parse raises ConfigError naming the file, the line and its text."""
    path = Path(path)
    text = path.read_text()
    if (was := _PARSED.get(str(path))) and was[0] == text:
        return copy.deepcopy(was[1])
    try:
        d = tomllib.loads(text)
        _PARSED[str(path)] = (text, copy.deepcopy(d))
        return d
    except tomllib.TOMLDecodeError as e:
        m = re.search(r"\(at line (\d+), column \d+\)", str(e))
        line = int(m.group(1)) if m else None
        what = (str(e)[:m.start()].strip() if m else str(e)) or "not valid TOML"
        rows = text.splitlines()
        quote = f"\n    {line} | {rows[line - 1].rstrip()}" if line and line <= len(rows) else ""
        where = f"{path} line {line}" if line else str(path)
        raise ConfigError(f"{where}: {what}{quote}", path=path, line=line) from None


# ---------- defaults / lookup ----------

def role_defaults(name: str) -> dict[str, Any]:
    d = {k: copy.deepcopy(f.default) for k, f in ROLE_SCHEMA.items()}
    d.update(ROLE_DEFAULTS.get(name, {}))
    return d


def default_tree(roles: tuple[str, ...] = CORE_ROLES) -> dict:
    tree: dict = {}
    for key, f in SCHEMA.items():
        _set_in(tree, key, copy.deepcopy(f.default))
    tree["roles"] = {r: role_defaults(r) for r in roles}
    return tree


def field_for(key: str) -> Field | None:
    if key in SCHEMA:
        return SCHEMA[key]
    parts = key.split(".")
    if len(parts) == 3 and parts[0] == "roles":
        return ROLE_SCHEMA.get(parts[2])
    return None


def _get_in(tree: dict, key: str, default: Any = KeyError) -> Any:
    cur: Any = tree
    for p in key.split("."):
        if not isinstance(cur, dict) or p not in cur:
            if default is KeyError:
                raise KeyError(key)
            return default
        cur = cur[p]
    return cur


def _set_in(tree: dict, key: str, value: Any) -> None:
    parts = key.split(".")
    cur = tree
    for p in parts[:-1]:
        nxt = cur.setdefault(p, {})
        if not isinstance(nxt, dict):
            raise ConfigError(f"{key}: {p} is not a table")
        cur = nxt
    cur[parts[-1]] = value


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


# ---------- the Config object ----------

@dataclass
class Config:
    data: dict                    # merged: defaults + file
    root: Path | None = None
    raw: dict = field(default_factory=dict)   # what the file actually says

    def get(self, key: str, default: Any = KeyError) -> Any:
        """Dotted lookup with schema defaults, e.g. get('commands.gate'), get('roles.developer.cap')."""
        try:
            return _get_in(self.data, key)
        except KeyError:
            f = field_for(key)
            if f is not None:
                parts = key.split(".")
                if parts[0] == "roles" and parts[1] in self.data.get("roles", {}):
                    return role_defaults(parts[1])[parts[2]]
                if parts[0] != "roles":
                    return f.default
            if default is KeyError:
                raise
            return default

    def roles(self) -> dict[str, dict[str, Any]]:
        """Enabled roles, each with every role key filled (model/effort resolved from [models])."""
        out = {}
        for name, over in (self.data.get("roles") or {}).items():
            r = _deep_merge(role_defaults(name), over or {})
            r["model"] = r.get("model") or self.get("models.default")
            r["effort"] = r.get("effort") or self.get("models.effort")
            out[name] = r
        return out

    def role(self, name: str) -> dict[str, Any]:
        roles = self.roles()
        if name not in roles:
            raise ConfigError(f"role '{name}' is not enabled (add it with `ak init` or `ak config set roles.{name}.kind team`)")
        return roles[name]

    def tree(self) -> dict:
        """A deep copy of the merged config, for code that wants a plain dict."""
        return copy.deepcopy(self.data)

    def needs_approval(self, action: str) -> bool:
        return bool(self.get(f"approvals.{action}", True))

    @property
    def state_dir(self) -> Path:
        return util.state_dir(self.root or util.project_root())


# ---------- format versions and migrations ----------
# The file says its format in [kit] config_version (missing = 1, files written before versions).
# MIGRATIONS[n] turns a version n-1 tree into version n, in place, and returns one line per change.
# `load` applies them in memory (an old file keeps working); `ak config migrate` writes the result.

# Old names still read from files written before the contract; validate warns about them.
RENAMED = {"launch.permissions": "launch.permission_mode", "limits.slots_browser": "limits.browser_slots"}
ROLE_RENAMED = {"gated": "merges"}


def _migrate_top_role(raw: dict) -> dict:
    """Solo setups: the lead is now "{project}'s Assistant". A solo config with
    [roles.lead] and no [roles.assistant] gets the table renamed, every override kept. Returns `raw` itself
    when there is nothing to do (so callers can tell), else a migrated copy. Team configs are untouched."""
    roles = raw.get("roles")
    if not (isinstance(roles, dict) and "lead" in roles and "assistant" not in roles):
        return raw
    if (raw.get("project") or {}).get("user_type", "solo") != "solo":
        return raw
    out = copy.deepcopy(raw)
    out["roles"] = {("assistant" if k == "lead" else k): v for k, v in out["roles"].items()}
    return out


def default_roles(user_type: str = "solo") -> tuple[str, ...]:
    """The roles a config without a [roles] table gets: solo has one top chat, the assistant."""
    return ("assistant", "developer", "reviewer") if user_type == "solo" else CORE_ROLES


def _m2_renames(raw: dict) -> list[str]:
    changes = []
    for old, new in RENAMED.items():
        osec, okey = old.split(".")
        nsec, nkey = new.split(".")
        body = raw.get(osec)
        if isinstance(body, dict) and okey in body:
            v = body.pop(okey)
            if not body:
                raw.pop(osec)
            if nkey in raw.get(nsec, {}):
                changes.append(f"dropped {old} (the file also sets {new})")
            else:
                raw.setdefault(nsec, {})[nkey] = v
                changes.append(f"renamed {old} -> {new}")
    for rname, rbody in (raw.get("roles") or {}).items():
        if isinstance(rbody, dict):
            for old, new in ROLE_RENAMED.items():
                if old in rbody:
                    v = rbody.pop(old)
                    if new in rbody:
                        changes.append(f"dropped roles.{rname}.{old} (the file also sets {new})")
                    else:
                        rbody[new] = v
                        changes.append(f"renamed roles.{rname}.{old} -> roles.{rname}.{new}")
    return changes


MIGRATIONS = {2: _m2_renames}
assert sorted(MIGRATIONS) == list(range(2, CONFIG_VERSION + 1)), "one migration per version step"


def file_version(raw: dict) -> int:
    v = (raw.get("kit") or {}).get("config_version", 1) if isinstance(raw.get("kit"), dict) else 1
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 1 else 1


def migrate_tree(raw: dict) -> tuple[dict, int, list[str]]:
    """(migrated copy, the file's version, change lines). Raises ConfigError for a newer format."""
    v = file_version(raw)
    if v > CONFIG_VERSION:
        raise ConfigError(f"config format v{v} is newer than this AgentryKit reads (v{CONFIG_VERSION}); "
                          "run `ak self-update`")
    out = copy.deepcopy(raw)
    changes: list[str] = []
    for step in range(v + 1, CONFIG_VERSION + 1):
        changes += MIGRATIONS[step](out)
    if v < CONFIG_VERSION:
        out.setdefault("kit", {})["config_version"] = CONFIG_VERSION
    return out, v, changes


def _migrate(raw: dict) -> dict:
    """In-memory migration for `load`: an old file reads as the current format; a newer one as it is."""
    raw = _migrate_top_role(raw)
    try:
        return migrate_tree(raw)[0]
    except ConfigError:
        return copy.deepcopy(raw)


def migrate_file(root: str | Path, dry_run: bool = False) -> tuple[int, list[str], Path | None]:
    """Write the migrated file (old one kept as config.toml.v<n>.bak). Returns (from version, changes, backup)."""
    root = Path(root)
    path = util.config_path(root)
    if not path.is_file():
        raise ConfigError("no .agentrykit/config.toml here or above; run `ak init` first")
    with util.file_lock(util.kit_dir(root) / ".config.lock", timeout=10):
        text = path.read_text()
        raw = parse_file(path)
        new, v, changes = migrate_tree(raw)
        if v == CONFIG_VERSION or dry_run:
            return v, changes, None
        errors, _ = validate(Config(data=_deep_merge(default_tree(roles=()), new), root=root, raw=new))
        if errors:
            raise ConfigError("the migrated file would not be valid: " + "; ".join(errors))
        bak = path.with_name(f"{path.name}.v{v}.bak")
        util.atomic_write(bak, text)
        save(root, new)
        return v, changes, bak


def load(root: str | Path | None = None, required: bool = False) -> Config:
    """Load the config for `root` (default: the project around the cwd).

    A missing file gives the defaults (check `cfg.raw` to tell); `required=True` raises instead.
    A file that is not valid TOML always raises ConfigError.
    """
    r = Path(root) if root else util.find_project_root()
    path = util.config_path(r) if r else None
    raw: dict = {}
    if path and path.is_file():
        raw = parse_file(path)
        _check_types(path, raw)
    elif required:
        raise ConfigError("no .agentrykit/config.toml here or above; run `ak init` first")
    base = default_tree(roles=())
    data = _deep_merge(base, _migrate(raw))
    if "roles" not in raw:
        data["roles"] = {r_: role_defaults(r_) for r_ in default_roles(_get_in(data, "project.user_type", "solo"))}
    return Config(data=data, root=r, raw=raw)


# ---------- validation ----------

TYPE_WORDS = {"str": "text in quotes", "bool": "true or false", "int": "a whole number", "float": "a number",
              "list": "a list like [\"a\", \"b\"]", "table": "a table", "strlist": "text or a list of text"}


def _type_ok(t: str, v: Any) -> bool:
    return {"str": isinstance(v, str), "bool": isinstance(v, bool),
            "int": isinstance(v, int) and not isinstance(v, bool),
            "float": isinstance(v, (int, float)) and not isinstance(v, bool),
            "list": isinstance(v, list), "table": isinstance(v, dict),
            "strlist": isinstance(v, str) or (isinstance(v, list) and all(isinstance(x, str) for x in v))}[t]


def _check_types(path: Path, raw: dict) -> None:
    """A value of the wrong type (max_chats = "four") is one ConfigError naming the file, the line, the
    key and the type it needs, the way a syntax error is, instead of a traceback wherever it is first used."""
    for sec, body in raw.items():
        if not isinstance(body, dict):
            continue
        items = [(f"roles.{n}.{k}", f"roles.{n}", k, ROLE_SCHEMA.get(k), v)
                 for n, rb in body.items() if isinstance(rb, dict) for k, v in rb.items()] if sec == "roles" \
            else [(f"{sec}.{k}", sec, k, SCHEMA.get(f"{sec}.{k}"), v) for k, v in body.items()]
        for key, table, k, f, v in items:
            if f is None or f.type not in TYPE_WORDS or _type_ok(f.type, v):
                continue
            line = _line_of(path, table, k)
            where = f"{path} line {line}" if line else str(path)
            raise ConfigError(f"{where}: {key} = {v!r}: expected {TYPE_WORDS[f.type]} ({f.type})",
                              path=path, line=line)


def _line_of(path: Path, table: str, key: str) -> int | None:
    """The line that sets `key` under [table] (the first such line; None when it cannot be told)."""
    cur = ""
    for n, row in enumerate(path.read_text().splitlines(), 1):
        m = re.match(r"\s*\[\s*([^\[\]]+?)\s*\]\s*(#.*)?$", row)
        if m:
            cur = m.group(1).replace('"', "").replace(" ", "")
        elif cur == table and re.match(rf"\s*[\"']?{re.escape(key)}[\"']?\s*=", row):
            return n
    return None


def _check(key: str, f: Field, v: Any) -> list[str]:
    errs = []
    t = f.type
    if not _type_ok(t, v):
        return [f"{key}: expected {t}, got {type(v).__name__} {v!r}"]
    if f.choices is not None and v not in f.choices:
        errs.append(f"{key}: {v!r} is not one of {', '.join(repr(c) for c in f.choices)}")
    if f.min is not None and v < f.min:
        errs.append(f"{key}: {v} is below the minimum {f.min}")
    if f.max is not None and v > f.max:
        errs.append(f"{key}: {v} is above the maximum {f.max}")
    if f.pattern is not None and not re.fullmatch(f.pattern, v):
        if f.pattern.startswith(MODEL_RE):
            errs.append(f"{key}: {v!r} is not a model name; use one of {', '.join(MODEL_ALIASES)} "
                        "or a full model id such as claude-sonnet-4-5")
        else:
            errs.append(f"{key}: {v!r} has the wrong format")
    if t == "list" and not all(isinstance(x, str) for x in v):
        errs.append(f"{key}: every item must be a string")
    return errs


def validate(cfg: Config | dict) -> tuple[list[str], list[str]]:
    """Return (errors, warnings). Unknown keys are warnings (typos); bad values are errors."""
    raw = cfg.raw if isinstance(cfg, Config) else cfg
    data = cfg.data if isinstance(cfg, Config) else _deep_merge(default_tree(roles=()), cfg)
    errors: list[str] = []
    warnings: list[str] = []
    sections = {k.split(".")[0] for k in SCHEMA} | {"roles"}
    for sec, body in raw.items():
        if sec not in sections:
            warnings.append(f"unknown section [{sec}]")
            continue
        if not isinstance(body, dict):
            errors.append(f"{sec}: must be a table")
            continue
        if sec == "roles":
            for rname, rbody in body.items():
                if not isinstance(rbody, dict):
                    errors.append(f"roles.{rname}: must be a table")
                    continue
                if rname not in ALL_ROLES and not re.fullmatch(r"[a-z][a-z0-9-]*", rname):
                    errors.append(f"roles.{rname}: role names are lowercase letters, digits and '-'")
                for k, v in rbody.items():
                    f = ROLE_SCHEMA.get(k)
                    if k in ROLE_RENAMED:
                        warnings.append(f"roles.{rname}.{k} is now roles.{rname}.{ROLE_RENAMED[k]}")
                    elif f is None:
                        warnings.append(f"unknown key roles.{rname}.{k}")
                    else:
                        errors += _check(f"roles.{rname}.{k}", f, v)
            continue
        for k, v in body.items():
            key = f"{sec}.{k}"
            f = SCHEMA.get(key)
            if key in RENAMED:
                warnings.append(f"{key} is now {RENAMED[key]} (still read; `ak config set {RENAMED[key]} ...` to move it)")
            elif f is None:
                warnings.append(f"unknown key {key}")
            else:
                errors += _check(key, f, v)
    # cross-field rules
    fv = file_version(raw) if isinstance(raw, dict) else 1
    if fv > CONFIG_VERSION:
        errors.append(f"kit.config_version: format v{fv} is newer than this AgentryKit (v{CONFIG_VERSION}); run `ak self-update`")
    elif fv < CONFIG_VERSION and migrate_tree(raw)[2]:
        warnings.append(f"config is format v{fv} (current v{CONFIG_VERSION}); `ak config migrate` updates it")
    for model, price in (data.get("tokens", {}).get("prices") or {}).items():
        if not (isinstance(price, list) and len(price) == 4
                and all(isinstance(x, (int, float)) and not isinstance(x, bool) and x >= 0 for x in price)):
            errors.append(f"tokens.prices.{model}: expected [in, cache_read, cache_write, out] USD per million tokens")
    for win, n in (data.get("capacity", {}).get("window_tokens") or {}).items():
        if win not in ("5h", "7d"):
            warnings.append(f"capacity.window_tokens.{win}: unknown window (use 5h or 7d)")
        elif not (isinstance(n, int) and not isinstance(n, bool) and n > 0):
            errors.append(f"capacity.window_tokens.{win}: expected a positive whole number of tokens")
    roles = data.get("roles") or {}
    if not roles:
        errors.append("roles: no role is enabled")
    if data.get("lead", {}).get("mode") == "chat" and "lead" not in roles and "assistant" not in roles:
        errors.append("lead.mode = 'chat' needs a [roles.assistant] or [roles.lead] (or set lead.mode = 'none')")
    if data.get("merge", {}).get("push") and data.get("approvals", {}).get("push", True):
        warnings.append("merge.push = true but approvals.push = true: merges will not push until the owner allows it")
    if data.get("merge", {}).get("mode") == "pr" and data.get("approvals", {}).get("push", True):
        warnings.append("merge.mode = pr but approvals.push = true: ak merge will refuse until the owner allows pushes")
    total_cap = sum(int((r or {}).get("cap", role_defaults(n)["cap"])) for n, r in roles.items() if isinstance(r, dict))
    mc = data.get("limits", {}).get("max_chats", 16)
    if isinstance(mc, int) and total_cap and total_cap < 1:
        errors.append("roles: every cap is 0")
    if isinstance(mc, int) and roles and mc < 1:
        errors.append("limits.max_chats must be at least 1")
    return errors, warnings


# ---------- TOML writer ----------

def _toml_str(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)   # JSON string escapes are valid TOML basic strings


def toml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return _toml_str(v)
    if isinstance(v, list):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{_key(k)} = {toml_value(x)}" for k, x in v.items()) + " }"
    raise ConfigError(f"cannot write {type(v).__name__} to TOML")


def _key(k: str) -> str:
    return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else _toml_str(k)


def dumps(tree: dict, comments: bool = True) -> str:
    """Write a config tree as TOML. Known sections come in schema order with help comments."""
    order = []
    for key in SCHEMA:
        s = key.split(".")[0]
        if s not in order:
            order.append(s)
    if "roles" not in order:
        order.insert(order.index("limits"), "roles")
    order += [s for s in tree if s not in order]
    lines = ["# AgentryKit project config. Edit by hand, with `ak config set <key> <value>`, or re-run `ak init`.",
             "# Every key: `ak config keys`. Check it: `ak config validate`.", ""]
    top_scalars = {k: v for k, v in tree.items() if not isinstance(v, dict)}
    for k, v in top_scalars.items():
        lines.append(f"{_key(k)} = {toml_value(v)}")
    for sec in order:
        body = tree.get(sec)
        if not isinstance(body, dict):
            continue
        if sec == "roles":
            if comments and body:
                lines.append(f"# {SECTION_HELP['roles']}")
            for rname, rbody in body.items():
                lines.append(f"[roles.{_key(rname)}]")
                for k, v in rbody.items():
                    f = ROLE_SCHEMA.get(k)
                    lines.append(_line(k, v, f.help if (f and comments) else None))
                lines.append("")
            continue
        if comments and sec in SECTION_HELP:
            lines.append(f"# {SECTION_HELP[sec]}")
        lines.append(f"[{_key(sec)}]")
        subtables = {}
        for k, v in body.items():
            if isinstance(v, dict):
                subtables[k] = v
                continue
            f = SCHEMA.get(f"{sec}.{k}")
            lines.append(_line(k, v, f.help if (f and comments) else None))
        lines.append("")
        for sk, sv in subtables.items():
            lines.append(f"[{_key(sec)}.{_key(sk)}]")
            for k, v in sv.items():
                lines.append(f"{_key(k)} = {toml_value(v)}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _line(k: str, v: Any, help_: str | None) -> str:
    s = f"{_key(k)} = {toml_value(v)}"
    return f"{s:<40} # {help_}" if help_ else s


def save(root: str | Path, tree: dict) -> Path:
    text = dumps(tree)
    tomllib.loads(text)   # never write a file we cannot read back
    return util.atomic_write(util.config_path(root), text)


# ---------- value parsing for `set` ----------

def parse_value(key: str, text: str) -> Any:
    f = field_for(key)
    t = f.type if f else None
    if t == "bool":
        low = text.strip().lower()
        if low in ("true", "yes", "on", "1"):
            return True
        if low in ("false", "no", "off", "0"):
            return False
        raise ConfigError(f"{key}: expected true/false, got {text!r}")
    if t == "int":
        try:
            return int(text)
        except ValueError:
            raise ConfigError(f"{key}: expected a whole number, got {text!r}") from None
    if t == "float":
        try:
            return float(text)
        except ValueError:
            raise ConfigError(f"{key}: expected a number, got {text!r}") from None
    if t == "list" or (t == "strlist" and text.strip().startswith("[")):
        s = text.strip()
        if s.startswith("["):
            try:
                return tomllib.loads(f"v = {s}")["v"]
            except tomllib.TOMLDecodeError as e:
                raise ConfigError(f"{key}: {e}") from None
        return [x.strip() for x in s.split(",") if x.strip()]
    if t == "table":
        try:
            v = tomllib.loads(f"v = {text.strip()}")["v"]
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"{key}: expected an inline table like {{ opus = [15, 1.5, 18.75, 75] }}: {e}") from None
        if not isinstance(v, dict):
            raise ConfigError(f"{key}: expected an inline table, got {text!r}")
        return v
    if t in ("str", "strlist"):   # a strlist given as "[...]" was parsed above
        return text
    # unknown key: best effort TOML literal, else string
    try:
        return tomllib.loads(f"v = {text}")["v"]
    except tomllib.TOMLDecodeError:
        return text


def _human_key(key: str, root=None) -> None:
    """Keys that loosen the guard are the human's: a chat (AGENTRYKIT_ROLE set) may not change them."""
    from . import owner, settings, strict
    if settings.human_only(key) and strict.is_owner() is False:   # strict: the uid decides
        raise ConfigError(owner.refusal(f"ak config set {key}"))
    role = owner.chat_role()                                  # env or process tree
    if role and settings.human_only(key, role, root):
        raise ConfigError(f"{key} is for the human to change, not a chat: ask them to run "
                          f"`ak config set {key} <value>` in their own terminal (or press s in the cockpit)"
                          f"{owner.note_47()}")


def _owner_copy(root: Path, key: str, value: Any) -> None:
    from . import owner
    if key == "launch.mode47" and owner.refusal(key, root=root) is None:
        from . import ownerstate
        ownerstate.set_mode47(root, None if value is None else bool(value))
    _owner_approval_copy(root, key, value)


def _owner_approval_copy(root: Path, key: str, value: Any) -> None:
    """approvals.* typed by the owner at their own terminal (owner.refusal) also goes to the owner's own copy, which is what the guard
    and ak merge trust (ownerstate.py). From a chat only the repo file changes, and that can
    tighten an approval, never loosen it."""
    from . import owner
    if key.startswith("approvals.") and owner.owner_only(key, allow_in_47=True, root=root) is None:   # kept
        from . import ownerstate
        ownerstate.set_owner_approval(root, key.split(".", 1)[1], None if value is None else bool(value))


def set_key(root: str | Path, key: str, text: str, force: bool = False) -> Any:
    """Set one key in the file, validate, write atomically under a lock. Returns the parsed value."""
    from . import owner
    root = Path(root)
    path = util.config_path(root)
    _human_key(key, root)
    if field_for(key) is None and not force:
        raise ConfigError(f"unknown key {key!r} (see `ak config keys`; --force to set it anyway)")
    with util.file_lock(util.kit_dir(root) / ".config.lock", timeout=10):
        raw = parse_file(path) if path.is_file() else {}
        value = parse_value(key, text)
        before, _ = validate(Config(data=_deep_merge(default_tree(roles=()), raw), root=root, raw=raw))
        if key == "launch.mode47" and value is True and owner.chat_role() and (why := owner.mode47_on_refusal(root)):
            raise ConfigError(why)                          # 47 mode: the top chat may turn it off, never on
        _set_in(raw, key, value)
        new = Config(data=_deep_merge(default_tree(roles=()), raw), root=root, raw=raw)
        errors, _ = validate(new)
        if fresh := [e for e in errors if e not in before]:     # a value that was already wrong blocks no other key
            raise ConfigError("; ".join(fresh))
        if errors:
            print("ak config: was already wrong, set it too: " + "; ".join(errors), file=sys.stderr)
        save(root, raw)
        _owner_copy(root, key, value)
        from . import trust
        if key in trust.KEYS and owner.refusal(key, allow_in_47=True, root=root) is None:   # the owner, or 47's top chat
            trust.approve(root, new)
    return value


def unset_key(root: str | Path, key: str) -> bool:
    root = Path(root)
    _human_key(key, root)
    path = util.config_path(root)
    with util.file_lock(util.kit_dir(root) / ".config.lock", timeout=10):
        raw = parse_file(path) if path.is_file() else {}
        parts = key.split(".")
        cur = raw
        for p in parts[:-1]:
            cur = cur.get(p)
            if not isinstance(cur, dict):
                return False
        if parts[-1] not in cur:
            return False
        del cur[parts[-1]]
        save(root, raw)
        _owner_copy(root, key, None)
    return True


# ---------- CLI ----------

def _fmt(v: Any) -> str:
    if isinstance(v, (dict, list, bool)) or v is None:
        return toml_value(v) if not isinstance(v, dict) else json.dumps(v)
    return str(v)


def _root_or_die() -> Path:
    r = util.find_project_root()
    if not r or not util.config_path(r).is_file():
        raise ConfigError("no .agentrykit/config.toml here or above; run `ak init` first")
    return r


def cmd_get(a) -> int:
    cfg = load(_root_or_die())
    try:
        v = cfg.get(a.key)
    except KeyError:
        print(f"ak: unknown key {a.key}", file=sys.stderr)
        return 2
    print(_fmt(v))
    return 0


def cmd_set(a) -> int:
    v = set_key(_root_or_die(), a.key, a.value, force=a.force)
    print(f"{a.key} = {toml_value(v)}")
    return 0


def cmd_unset(a) -> int:
    ok = unset_key(_root_or_die(), a.key)
    print(f"{a.key}: {'removed (default applies)' if ok else 'was not set'}")
    return 0


def cmd_show(a) -> int:
    cfg = load(_root_or_die())
    tree = dict(cfg.data)
    tree["roles"] = cfg.roles()
    if a.json:
        print(json.dumps(tree, indent=2))
    else:
        sys.stdout.write(dumps(tree, comments=False))
    return 0


def cmd_keys(a) -> int:
    rows = []
    for k, f in SCHEMA.items():
        rows.append((k, f))
    for k, f in ROLE_SCHEMA.items():
        rows.append((f"roles.<name>.{k}", f))
    if a.json:
        print(json.dumps([{"key": k, "type": f.type, "default": f.default, "help": f.help,
                           "choices": list(f.choices) if f.choices else None} for k, f in rows], indent=2))
        return 0
    for k, f in rows:
        extra = " (" + "|".join(c or '""' for c in f.choices) + ")" if f.choices else ""
        print(f"{k:<34} {f.type:<5} default {toml_value(f.default):<22} {f.help}{extra}")
    print(f"\nroles: core {', '.join(CORE_ROLES)}; optional {', '.join(OPTIONAL_ROLES)}")
    return 0


def cmd_validate(a) -> int:
    root = _root_or_die()
    cfg = load(root)
    errors, warnings = validate(cfg)
    from agentrykit import plugin_api as PA
    pe, pw = PA.validate_enabled(root)
    errors, warnings = errors + pe, warnings + pw
    for w in warnings:
        print(f"warning: {w}")
    for e in errors:
        print(f"error: {e}")
    if not errors:
        print(f"ok: {util.config_path(root)}")
    return 1 if errors else 0


def cmd_path(a) -> int:
    r = util.find_project_root()
    if not r:
        print("ak: not inside a project", file=sys.stderr)
        return 1
    print(util.state_dir(r, create=False) if a.state
          else util.config_path(r))
    return 0


def _wrap(fn):
    def run(a):
        try:
            return fn(a)
        except ConfigError as e:
            print(f"ak config: {e}", file=sys.stderr)
            return 2
    return run


def cmd_migrate(a) -> int:
    v, changes, bak = migrate_file(_root_or_die(), dry_run=a.dry_run)
    if v == CONFIG_VERSION:
        print(f"config is already format v{CONFIG_VERSION}")
        return 0
    for c in changes:
        print(f"  {c}")
    if a.dry_run:
        print(f"would update format v{v} -> v{CONFIG_VERSION} ({len(changes)} change(s)); run `ak config migrate`")
    else:
        print(f"updated format v{v} -> v{CONFIG_VERSION}; old file kept as {bak.name}. Commit it: the team shares it")
    return 0


def register(sub) -> None:
    p = sub.add_parser("config", help="read or change .agentrykit/config.toml")
    cs = p.add_subparsers(dest="config_cmd", metavar="<get|set|unset|show|keys|validate|migrate|path>")
    g = cs.add_parser("get", help="print one value, e.g. ak config get commands.gate")
    g.add_argument("key")
    g.set_defaults(func=_wrap(cmd_get))
    s = cs.add_parser("set", help="set one value, e.g. ak config set limits.max_chats 3")
    s.add_argument("key")
    s.add_argument("value")
    s.add_argument("--force", action="store_true", help="allow a key the schema does not know")
    s.set_defaults(func=_wrap(cmd_set))
    u = cs.add_parser("unset", help="remove a key so its default applies")
    u.add_argument("key")
    u.set_defaults(func=_wrap(cmd_unset))
    sh = cs.add_parser("show", help="print the effective config (file + defaults)")
    sh.add_argument("--json", action="store_true")
    sh.set_defaults(func=_wrap(cmd_show))
    k = cs.add_parser("keys", help="list every key with its type, default and meaning")
    k.add_argument("--json", action="store_true")
    k.set_defaults(func=_wrap(cmd_keys))
    v = cs.add_parser("validate", help="check the file; exit 1 on errors")
    v.set_defaults(func=_wrap(cmd_validate))
    m = cs.add_parser("migrate", help="update an older config file to this kit's format (keeps a .bak)")
    m.add_argument("--dry-run", action="store_true", help="print the changes, write nothing")
    m.set_defaults(func=_wrap(cmd_migrate))
    pa = cs.add_parser("path", help="print the config file path (or --state for the state dir)")
    pa.add_argument("--state", action="store_true")
    pa.set_defaults(func=_wrap(cmd_path))
    p.set_defaults(func=lambda a: (p.print_help(), 0)[1])
