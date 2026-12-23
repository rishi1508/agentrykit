# Phone push: design only (not built)

The wish: an optional push to your phone when a decision arrives or a chat loops. Built so far: the page's tab title counts what waits on you, and a desktop notification (asked for on a click, never on
load) names each new decision while the tab is in the background. `ak home web --lan` lets a phone on the
same Wi-Fi open the page. This note is the design for the push itself, for when it is wanted.

## What is sent

One push per new decision (a ticket enters the owner's queue), and one when a chat is seen looping (it
died and restarted too often). The text is short and holds no ticket content beyond the title:
`acme-app: Dev 2 needs you on "Pay with UPI"`. Never the question, a diff, a key or a link with the key: a
push service sees every message.

## How

- **Sender:** the machine ticker (`home_tick`), which already sees the queue every tick. It keeps the set
  of decision ids it has pushed in `<state>/agentrykit/_owner/pushed.json`, so a restart never repeats one.
- **Channel, first choice: ntfy.** One `POST https://ntfy.sh/<topic>` (or a self-hosted ntfy URL) with the
  text. The phone app subscribes to the topic. No account, no SDK, stdlib `urllib` only. The topic is a
  long random name made by `ak home push --setup` and kept in `_owner/` (the guard keeps chats out), so a
  worker cannot read it or send pushes as the owner.
- **Other channels** behind the same one-function interface later: a Slack or Telegram webhook URL. Web
  Push (VAPID) is ruled out: it needs a secure origin, and the page is plain http on 127.0.0.1 or the LAN.
- **Settings** (machine `[home]` table): `push` = `off` (default) | `ntfy`; `push_quiet` = `22-07`
  (hours with no push; the queue and tab title still count). Turning it on is the owner's step in their own
  terminal (`ak home push --setup` prints the topic and a test message), never a chat's.
- **Tapping the push** opens the app, which shows the text only. Answering still needs the page: on the same
  Wi-Fi via `--lan`, or later through a tunnel the owner chooses. The push carries no answer buttons, so a
  leaked topic can tell someone that work waits, never approve it.

## Tests when built

A fake ntfy server on 127.0.0.1: one POST per new decision, none on restart, none in quiet hours, no ticket
text beyond project, worker and title, and `ak home push --setup` refused from an agent's environment.
