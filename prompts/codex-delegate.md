## Codex CLI

These rules apply to your harness.

- Codex's sandbox blocks access to the herdr UNIX socket. For every `"{RUNNER}" run …` command (`run finish`, `run fail`, `run notify`, `run phase`), request escalation / run outside the Codex sandbox so the runner can reach the herdr socket, update tab labels, and deliver notifications.
- Invoke `"{RUNNER}" run …` commands directly without unnecessary shell wrappers.
