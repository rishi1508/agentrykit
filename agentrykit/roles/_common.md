## Spend tokens like money
- Read only what the ticket needs: grep, then read the part. Never read `.agentrykit/rules.md` whole; read the rule by number.
- Long commands (tests, builds) run in the background; wait for the completion notice. No sleep or poll loops.
- Keep output short (`| tail -40`, quiet reporters). At most {{subagents}} sub-agents per ticket, model {{model}}.
- A sub-agent that rested over 5 minutes pays for its whole context again: put follow-up questions to it at once and together; later, start a fresh one with a short brief (files, question, what is settled).
- Too big for one chat? Stop at a clean point, commit, `ak board requeue T-n --note "handover: state, branch, next step"`, `ak retire`.
