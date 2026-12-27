---
name: delegate
description: Delegate implementation plan execution to another agent/model in a clean interactive herdr tab using superpowers (subagent or native mode), keeping the current session free. Use when the user asks to delegate a plan, invokes /herdr-review:delegate, or wants another harness/model in herdr to execute an approved plan. Requires HERDR_ENV=1.
---

# herdr-review: delegate plan execution

You are the launcher. You collect the target profile, explicit `superpowers` execution mode (`subagent` or `native`), plan path, optional design path, session context summary, and optional extra instructions, check the default-branch guard, call `<runner> delegate`, show its summary, and end your turn immediately (fire-and-forget). You never wait for plan execution to finish — the delegated agent runs in its own interactive herdr tab (`dl: <тема>`), verifies `superpowers` availability before editing any file (stopping with an error if unavailable), executes the plan, stops before branch finishing, writes `report.md` before `run finish`, and leaves the tab open so the user can continue there or return here.

## 1. Preconditions

```bash
test "${HERDR_ENV:-}" = 1 && echo inside-herdr
```

If this prints nothing, tell the user «сессия не внутри herdr — запустите её в панели herdr» and stop.

Find the runner `<runner>` as a literal absolute path: `<plugin_root>/bin/herdr-review`, two levels up from the real path of this skill's `SKILL.md` directory (the path given for this skill in Antigravity's "Available skills" list, or the skill base directory in Claude Code). Always resolve it with one standalone `realpath "<skill_dir>/../../bin/herdr-review"` call: it also follows a symlinked skill directory (such as under `~/.agents/skills/`), which the path itself does not reveal. If that file does not exist, resolve `command -v herdr-review`. If neither exists, say so and stop. Substitute that literal path directly into every command below without quotes (quote it only if the path contains spaces or shell metacharacters) — never rely on a shell variable persisting across tool calls.

When `BypassSandbox` is available on the shell tool (Antigravity's terminal sandbox), pass `BypassSandbox: true` from the first call for checking or resolving `<runner>` (`test`, `realpath`, `command -v`) as well as every `<runner>` and `herdr` command — never treat a sandboxed check failure as a missing runner — and run each command directly without `$(...)`, backticks, redirections, or quotes around `<runner>` (unless it contains spaces or shell metacharacters) so `agy` prefix permission rules apply.

Non-git workspaces are allowed; the runner refuses unsafe roots such as `/` and `$HOME`.

## 2. Read the config

```bash
<runner> profiles --json
```

Exit 1 → print its stderr to the user verbatim and stop. Never edit the config file: it is the user's.

## 3. Arguments

Recognise, in any order:

- A profile name matching `profiles` (or `profile=<name>`).
- Execution mode: `subagent` / `subagent-driven` / `sdd` → `subagent`; `native` / `inline` / `executing-plans` → `native` (or `mode=subagent|native`).
- `focus` → pass `--focus` to switch to the new tab after launch.
- `title=<text>` (or an explicit user-requested tab name) → pass as `--title "<title>"`.
- Explicit file paths for the implementation plan and/or design document.
- Anything else is free text → additional instructions for the delegated agent.

## 4. Missing required parameters and default-branch guard

Use the host's question tool: `AskUserQuestion` (Claude Code), `ask_user_question` (Grok), `ask_question` (Antigravity); on a host without one, ask in plain text and take the next message as the answer. Ask only what is missing, one question at a time:

1. **Profile** (if not provided) — single-select over the profile names from `profiles --json`; paginate at most 4 options per page on hosts whose question tool caps options (such as Claude Code), or show all profiles in one list on hosts without a 4-option limit (such as Antigravity's `ask_question`). «Other» is not a profile: re-ask. With a single profile in `profiles --json`, skip this question, use that profile, and say so.
2. **Mode** (if not provided) — single-select:
   - `subagent` (`superpowers:subagent-driven-development`)
   - `native` (`superpowers:executing-plans`)
3. **Default-branch guard:** If the workspace is a git repository, check the current branch and default branch directly:
   ```bash
   git branch --show-current
   ```
   ```bash
   git symbolic-ref --short refs/remotes/origin/HEAD
   ```
   If `origin/HEAD` is unset, treat `master` and `main` as the default branch; outside a git repository, skip this check. If the current branch is the default branch (`master`, `main`, or matches `origin/HEAD` after stripping the `origin/` prefix), explicitly warn the user in Russian that delegated implementation commits will land directly on the default branch and ask for explicit confirmation before launching. If the user declines, stop without launching.

## 5. Documents, context summary, and instructions

- **Plan (required):** Identify the implementation plan file path from arguments or the current session context. Never invent a path. If the plan file is unknown, ask the user for its path before proceeding.
- **Design (optional):** Include `--design "<design_path>"` when a design document exists in arguments or session context; omit it if none exists.
- **Session context (`--context-file`):** Summarize relevant context from this session that is not captured in the design/plan files (key rationale, rejected alternatives, user rulings, edge cases, caveats). Write it using the host's file-write tool **outside the repository, in a private location** — your host's own private scratch directory when it has one (the conversation scratch directory on `agy`, the session scratchpad in Claude Code); otherwise `~/.cache/herdr-review/` (for example `~/.cache/herdr-review/herdr-review-context-<id>.md`), created first with `mkdir -p -m 700 ~/.cache/herdr-review` — never a shared directory such as `/tmp`, where other users of the machine can read the file. Pass `--context-file "<context_file>"`. Never pass multi-line Markdown through shell arguments and never dirty the repository. Omit if nothing extra needs transferring.
- **Additional instructions:** Pass `--instructions "<text>"` only for short plain single-line text free of quotes, backticks, `$`, and shell metacharacters; otherwise write them via the host's file-write tool **outside the repository, in a private location** (same private scratch directory or `~/.cache/herdr-review/herdr-review-instructions-<id>.md`, never `/tmp`) and pass `--instructions-file "<instructions_file>"`.

## 6. Launch (fire-and-forget)

```bash
<runner> delegate --profile "<profile>" --mode "<mode>" --plan "<plan_path>" --design "<design_path>" --context-file "<context_file>" --title "<title>"
```

Include only the optional flags that apply (`--design`, `--context-file`, `--instructions` / `--instructions-file`, `--title`, `--focus`). For `--title "<title>"`, use `title=<text>` if given; otherwise derive a concise 1–3 word semantic title from the plan, design, or session context — short plain text free of quotes, backticks, `$`, `:`, and shell metacharacters (e.g. `tab-names`, `auth-retry`, or a short Russian phrase matching the session). If no clear topic is known, omit `--title` and let the runner derive one automatically.

`delegate` typically takes 15–60 s while opening the tab and verifying the agent started working (an `agy` agent can take longer if it is slow to finish startup or needs a single retry): if the shell tool moves it to the background (e.g. after 10 s in Antigravity), wait for its completion notification without polling, timers, or reporting early, then handle the exit code below.

**Exit 0 →** Show the summary as printed (run dir, agent name, tab and label `dl: <тема>`, profile, mode, skill, `herdr agent focus <name>`, `<runner> status --kind delegate`, `<runner> close --kind delegate`). If the output carries `warning:` lines (for example «a delegation is still running: …» for an earlier delegation in this workspace), show them to the user. Note that if the user finishes manually without the agent running `run finish` they can record completion with `<runner> run finish --run "<run_dir>"`, remind the user in Russian that they can continue directly in the delegated tab or stay here and run `/herdr-review:done` once the completion notification arrives to audit the result and close the tab safely, and end your turn immediately.

**Exit 1 →** Show stderr verbatim. Two cases you can help with:

- «failed to start … Tab … is left open»: the message says why. The runner answers the trust dialogs of Claude Code, Codex, and Grok by itself, never answers Claude Code's MCP approval dialog, Claude Code's `--add-dir` dialog, or `agy`'s trust or login screens, and refuses to prompt into a Codex startup update screen or running installer. For any other screen (a dialog you do not recognise), run `herdr agent read "<name>" --source visible --lines 60`, show the error and that screen verbatim, and stop: never press keys in that tab and never ask the user which answer to give.
- «did not start working … Re-prompt by hand»: run the printed `herdr agent prompt …` once. If it stalls again, report and stop. An `agy` agent's error prints no such command: show it verbatim and stop; never send an `agy` agent a prompt with `herdr agent prompt`, which could approve a dialog herdr does not see.

## 7. Later

«Как там делегирование?» → relay the output of:

```bash
<runner> status --kind delegate
```

«Делегирование закончилось» / «проверь итоги делегирования и закрой вкладку» / «посмотри что сделал делегат» → use `/herdr-review:done` to audit what the delegated agent did against this session's context, the plan, and actual git/workspace changes and close its tab safely.

«Закрой вкладку делегирования» (plain tab closing without auditing) → relay the output of:

```bash
<runner> close --kind delegate
```

Delegated tabs are never auto-closed on finish (even when `settings.close_agents_on_finish: true`), and `close` refuses to close a delegate run implicitly — always pass `--kind delegate` or its `<run_dir>`. It also refuses a live `delegated` tab unless the user asks for `--force`, and must run in the herdr session where the run was launched. After a failed launch `latest-delegate` still points at the previous run: pass the `Run directory:` from the launch error instead. Outside git, `latest-delegate` is keyed by the exact workspace directory, so run `status` / `close` from that directory or pass `--run "<run_dir>"`.

If you finish the delegated work manually in that tab without the agent running `run finish`, record completion and commits with:

```bash
<runner> run finish --run "<run_dir>"
```

If a `delegated` agent sits idle and appears not to have started, inspect its tab first with `herdr agent read "<name>" --source visible --lines 60`. Only if the transcript is empty and the handoff never started (never if the agent already finished without running `run finish` or is waiting for your answer), re-send the handoff with:

```bash
<runner> run prompt "<name>" --run "<run_dir>"
```

Unlike raw `herdr agent prompt`, for an `agy` agent `run prompt` checks the sensor first and sends nothing while a readable sensor file reports a confirmation dialog.
