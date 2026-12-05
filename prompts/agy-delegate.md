## Antigravity CLI

These rules apply to your harness and override generic shell assumptions where they differ.

- Your shell tool runs commands in a sandbox that cannot reach herdr or the runner, keeps `.git` read-only, and has no network. From the first call, pass `BypassSandbox: true` for `{RUNNER} …`, `git add`, `git commit`, `herdr …`, and any command that needs network access or files outside the sandbox.
- Run every `{RUNNER} …` command verbatim as written: do not add quotes around `{RUNNER}`, no shell redirections (`2>&1`, `>`, `<`), no `$(…)`, backticks, or `<(…)` — those disable agy's prefix allow-rules and trigger permission prompts.
- When a command moves to the background, end your turn and wait for the wakeup notification; set no timer to poll it.
- You do not load `CLAUDE.md` automatically: read the repository's `CLAUDE.md` files (root and relevant subdirectories) and `.claude/rules/`, if present, and follow them.
- **Mandatory propagation to subagents (`subagent` mode):** When dispatching any implementer or reviewer subagent under `superpowers:subagent-driven-development`, you MUST include in EVERY subagent prompt:
  1. The `BypassSandbox: true` rule for `git add`, `git commit`, and any tests or commands requiring network or outside-sandbox access (subagents do not inherit this handoff prompt, and `superpowers`' `antigravity-tools.md` does not cover sandbox rules);
  2. The instruction to read and follow the repository's `CLAUDE.md` files and `.claude/rules/`, if present.
