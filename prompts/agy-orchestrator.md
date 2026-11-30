## Antigravity CLI

These rules are for your harness.

- Your shell tool runs commands in a sandbox that cannot reach herdr or the runner. Run every `"{RUNNER}" …` and `herdr …` command with `BypassSandbox` set to true.
- `run wait` moves to the background: end your turn; you are woken when it ends. Set no timer to poll it, and start no second `run wait` while one runs.
- You do not load `CLAUDE.md` on your own: read the repository's `CLAUDE.md` files (the root's and those of the directories of the files you check) and `.claude/rules/`, if present, and follow them.
