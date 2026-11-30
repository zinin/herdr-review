## Antigravity CLI

These rules are for your harness and override the heavy-command rules where they differ.

- Your shell tool runs commands in a sandbox that cannot reach herdr or the runner, keeps `.git` read-only and has no network. From the first call, set `BypassSandbox` to true for `"{RUNNER}" exclusive …`, `git add`, `git commit`, and any command that needs the network or files outside the repository and the run directory.
- A command may move to the background. You may then end your turn: you are woken when it ends. Set no timer to poll it. Write your result and reply DONE only after every command you started has ended and you have read its output.
- You do not load `CLAUDE.md` on your own: read the repository's `CLAUDE.md` files (the root's and those of the directories you work in) and `.claude/rules/`, if present, and follow them.
