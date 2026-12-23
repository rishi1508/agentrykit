# Security policy

AgentryKit starts AI agents that run commands in your repository, so a hole in its guard, merge gate,
web page or installer matters. What the kit protects and what it does not is in [docs/SAFETY.md](docs/SAFETY.md).

## Supported versions

Only the latest release (and `main`) gets security fixes. The project is pre-1.0.

## Reporting a vulnerability

**Do not open a public issue, pull request or discussion for a security problem.**

Report it privately on GitHub: open the repository's **Security** tab and choose **Report a vulnerability**
(GitHub's private vulnerability reporting). Only the maintainers can read it, and you can follow the answer there.

Include:

- the version (`ak --version`) or commit, your OS and Python version;
- what you ran and what happened, with the smallest steps that reproduce it;
- what an attacker gains (for example: a blocked command runs, a merge skips the gate, the web page
  answers without its token, a file is written outside the project or state directory).

You should get an acknowledgement within 7 days. Please allow up to 90 days for a fix before you publish
details; you will be credited in the changelog unless you ask not to be.

## In scope

- The guard hook letting through a command it says it blocks (push, tag, deploy, destructive commands).
- A merge reaching the main branch without passing the gate.
- The local web page (`ak home web`) acting without its per-run token, or for another origin or host.
- Secrets or tokens written to logs, tickets or files readable by other users.
- Install, update, uninstall or plugin loading running code the user did not consent to.

## Out of scope

- What an agent does inside the permissions you gave it (see `docs/SAFETY.md`).
- Vulnerabilities in Claude Code, tmux, git or Python themselves: report those upstream.
