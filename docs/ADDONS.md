# Add-ons

AgentryKit needs git, Python, tmux and Claude Code, signed in. Everything on this page is
optional and off until you turn it on. `ak setup --check` shows what is on.

## Ardia browser

`ak setup --browser ardia` tells every chat to browse only with the Ardia browser, each in its own tabs, and puts a
small `ardia` wrapper on the chats' PATH. It needs the Ardia app and its `ardia` command. `ak setup --browser none`
turns it off. A running chat reads the rule when it is next started.

## Slack alerts

When a chat is stuck, Home writes a small JSON file to `~/.local/state/agentrykit/_home/slack-outbox/`, if that folder
exists. A program of yours (a Slack bridge) sends it and deletes it. The kit ships no bridge yet; without the folder,
alerts stay in Home and in `_home/tick.log`. Each file holds `{"id": ..., "kind": "owner_note", "text": ...}`.

## Phone watcher

For projects that test on real Android phones. It tells Home and the projects you name when a phone is plugged in or
out. It needs `adb`. List your phones in `~/.local/state/agentrykit/_home/phone-watch/devices.json`:

```json
{"devices": {"SERIAL": "test phone"}, "projects": {"SERIAL": ["acme-app"]}}
```

Then keep `python3 tools/phone-watch.py` running (a systemd user service, or a terminal). `PHONE_ADB` names another `adb`.
