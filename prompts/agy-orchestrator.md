## Antigravity CLI

These rules are for your harness.

- Your shell tool runs commands in a sandbox that cannot reach herdr or the runner. Run every `{RUNNER} …` and `herdr …` command with `BypassSandbox` set to true. Run them as written: do not add quotes around `{RUNNER}`, no redirection (`2>&1`, `>`, `<`), no `$(…)`, backticks or `<(…)` — they turn off agy's prefix rules, and auto mode would then ask with nobody to answer.
- Any `{RUNNER} …` command may move to the background: `run wait` always does, and `run start-reviewers`, `run start-fixer`, `run collect` or `run prompt` may when they take longer. Then end your turn: you are woken when it ends. Set no timer to poll it, and start no other `{RUNNER} …` command while one runs in the background.
- A reply without a tool call ends your turn, and then nothing wakes you unless a command still runs in the background. Until Phase 6 is done, end your turn only while a `{RUNNER} …` command runs in the background or when a question waits for the user (a disputed issue, the drift question). Print the Phase 3 table and call the next command in the same reply, and so with every other progress message.
- A `{RUNNER} …` or `herdr …` command that failed without `BypassSandbox` proves nothing, since the sandbox hides them: run it again with `BypassSandbox` before ground rule 5 applies.
- You do not load `CLAUDE.md` on your own: read the repository's `CLAUDE.md` files (the root's and those of the directories of the files you check) and `.claude/rules/`, if present, and follow them.
