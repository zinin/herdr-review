---
name: design-review
description: Run a parallel multi-model design or implementation plan review inside herdr — N read-only reviewers critique your design doc, plan, or unwritten brainstorming draft against the codebase in their own tabs while this session supervises, triages, and applies fixes directly. Use when the user asks for a design review, plan review, second opinion from other models inside herdr, or invokes /herdr-review:design-review. Requires HERDR_ENV=1.
---

# herdr-review: parallel design & plan review

You are the calling session supervising a parallel design/plan review in herdr tabs. You own the brainstorming context and the original documents; the reviewers run read-only in separate herdr tabs (`dr: <тема>` for a single reviewer, or `dr <тема>: <профиль>` when 2+ reviewers run in parallel), and the `herdr-review` CLI manages tabs, state, and collection. There is no separate orchestrator tab: you prepare the run, load the generated caller guide via `run caller`, start and supervise the reviewers, verify findings against the codebase, apply clear fixes directly to the original files (never auto-committing), walk through disputed items one at a time, and finish with `run finish`.

## 1. Preconditions

```bash
test "${HERDR_ENV:-}" = 1 && echo inside-herdr
```

If this prints nothing, tell the user «сессия не внутри herdr — запустите её в панели herdr» and stop.

Find the runner `<runner>` as a literal absolute path: `<plugin_root>/bin/herdr-review`, two levels up from the real path of this skill's `SKILL.md` directory (the path given for this skill in Antigravity's "Available skills" list, or the skill base directory in Claude Code). Always resolve it with one standalone `realpath "<skill_dir>/../../bin/herdr-review"` call: it also follows a symlinked skill directory (such as under `~/.agents/skills/`), which the path itself does not reveal. If that file does not exist, resolve `command -v herdr-review`. If neither exists, say so and stop. Substitute that literal path directly into every command below without quotes (quote it only if the path contains spaces or shell metacharacters) — never rely on a shell variable persisting across tool calls.

When `BypassSandbox` is available on the shell tool (Antigravity's terminal sandbox), pass `BypassSandbox: true` from the first call for checking or resolving `<runner>` (`test`, `realpath`, `command -v`) as well as every `<runner>` and `herdr` command — never treat a sandboxed check failure as a missing runner — and run each command directly without `$(...)`, backticks, redirections, or quotes around `<runner>` (unless it contains spaces or shell metacharacters) so `agy` prefix permission rules apply.

Non-git workspaces (greenfield directories) are supported; the runner refuses unsafe roots such as `/` and `$HOME`.

## 2. Read the config

```bash
<runner> profiles --json
```

Exit 1 → print its stderr to the user verbatim and stop. Never edit the config file: it is the user's.

## 3. Arguments

Recognise, in any order:

- A preset name from `presets` (uses its `reviewers` list), e.g. `default`.
- Bare profile name(s) from `profiles` (`codex`, `codex,grok`) or `reviewers=a,b`.
- `autodecide` or `no-autodecide`.
- `title=<text>` (or an explicit user-requested tab name) → pass as `--title "<title>"`.
- Explicit file paths pointing to a design document and/or implementation plan.
- Anything else is free text → reviewer focus / notes.

## 4. Interactive questions (only when unspecified)

Use the host's question tool: `AskUserQuestion` (Claude Code), `ask_user_question` (Grok), `ask_question` (Antigravity); on a host without one, ask in plain text and take the next message as the answer. Ask one question at a time:

1. **Reviewers** (only if no preset, bare profile name(s), or `reviewers=` were given) — multi-select over the profile names from `profiles --json` (mark members of `presets.default.reviewers` with ★ when present); paginate at most 4 options per page on hosts whose question tool caps options (such as Claude Code), or show all profiles in one list on hosts without a 4-option limit (such as Antigravity's `ask_question`). «Other» is not a profile: re-ask. With a single profile in `profiles --json`, skip this question, use that profile, and say so.
2. **Autodecide** (only if no preset, bare profile name(s), or `reviewers=` were given and neither `autodecide` nor `no-autodecide` was passed) — «да / нет» (default from `settings.autodecide`).
3. **Target** (only when both a design doc and a plan doc exist in the session context and the user did not specify which to review) — single-choice: «Только дизайн» / «Дизайн и план» / «Только план».

## 5. Targets, draft, context, and notes

Detect the design and/or plan paths from arguments or the current session (paths inside the workspace or external paths such as `~/.claude/plans/` or Antigravity artifacts under `~/.gemini/antigravity-cli/brain/` — the runner stages external files into `<run_dir>/docs/` automatically).

- **Unwritten in-chat draft:** If neither a design file nor a plan file exists yet (early brainstorming), write the current design draft using the host's file-write tool **outside the repository, in a private location** — your host's own private scratch directory when it has one (the conversation scratch directory on `agy`, the session scratchpad in Claude Code); otherwise `~/.cache/herdr-review/` (for example `~/.cache/herdr-review/herdr-review-draft-<id>.md`), created first with `mkdir -p -m 700 ~/.cache/herdr-review` — never a shared directory such as `/tmp`, where other users of the machine can read the file. Pass `--draft-file "<draft_file>"`. Never pass Markdown drafts through shell arguments and never dirty the repository.
- **Session context:** Summarize important settled decisions, constraints, and non-goals from this session that are not yet captured in the documents, write them via the host's file-write tool **outside the repository, in a private location** (same private scratch directory or `~/.cache/herdr-review/herdr-review-context-<id>.md`, never `/tmp`), and pass `--context-file "<context_file>"`. Omit when the documents already capture everything.
- **Notes:** Pass `--notes "<text>"` only for short plain single-line text free of quotes, backticks, `$`, and shell metacharacters; for anything longer, multi-line, or containing Markdown/special characters, write it via the host's file-write tool **outside the repository, in a private location** (same private scratch directory or `~/.cache/herdr-review/herdr-review-notes-<id>.md`, never `/tmp`) and pass `--notes-file "<notes_file>"`.
- If neither files nor an in-chat draft exist in this session, ask the user for the document path(s) before proceeding.

## 6. Two-step launch and supervision

### Step 1 — Prepare the run

```bash
<runner> design-review --reviewers "<profiles>" --design "<design_path>" --context-file "<context_file>" --title "<title>" --json
```

Compose only the flags that apply: `--preset <name>` or `--reviewers a,b`; `--design`, `--plan`, and/or `--draft-file`; optional `--context-file`; optional `--notes` or `--notes-file`; `--autodecide` or `--no-autodecide` when explicitly chosen; `--title "<title>"` using `title=<text>` if given or otherwise a concise 1–3 word plain semantic title derived from the design, plan, draft, or session context (short plain text free of quotes, backticks, `$`, `:`, and shell metacharacters, e.g. `tab-names`, `auth-retry`, or a short Russian phrase matching the session — omit only if no clear topic is known so the runner falls back automatically). Exit 1 → show stderr verbatim and stop.

Parse `run_dir` from the JSON output. If `warnings` (such as an unfinished earlier design-review) or `skipped` profiles are non-empty, note them to the user.

### Step 2 — Load `<run_dir>/caller.md` and execute it

```bash
<runner> run caller --run "<run_dir>"
```

Read the `content` field from the JSON output (using `run caller` avoids out-of-workspace file permission prompts under strict sandboxes) and follow every phase in that guide to completion:

1. Start all reviewers (always one tab per reviewer):
   ```bash
   <runner> run start-reviewers --run "<run_dir>"
   ```
2. Supervise with `<runner> run wait --run "<run_dir>"` (pass `--checkin 90` on hosts with a 2-minute shell timeout such as OpenCode) and `<runner> run collect --run "<run_dir>"`, applying every dialog and safety rule in `caller.md` (never answer Claude Code's MCP or `--add-dir` dialogs or `agy`'s trust or login screens; never pick `Always allow` in OpenCode or `agy`). If `run start-reviewers`, `run wait`, `run collect`, or `run prompt` moves to the background (e.g. after 10 s in Antigravity), end your turn and wait for its completion notification without polling, timers, or parallel `<runner>` calls.
3. Fetch collected reviews without out-of-workspace reads:
   ```bash
   <runner> run reviews --run "<run_dir>"
   ```
4. Report any unexpected git drift reported by `run collect` as a non-blocking Russian note.
5. Deduplicate findings, verify every claim against the real codebase and session context, and classify into **AUTO** (edit the **original** design/plan files directly or update the in-chat draft — never edit staged copies under `<run_dir>/docs/` and never auto-commit), **DISMISSED** (with a concrete 1-line Russian justification), and **DISPUTED** (walk through **one at a time** with pros/cons and one clear recommendation).
6. **Mid-review `/herdr-review:auto-decide`:** If the user says «авто» / «дальше сам» / «решай сам» OR invokes `/herdr-review:auto-decide` in this session at any point while this `design-review` run is in progress, treat it as «авто» for this run: call
   ```bash
   <runner> run autodecide --run "<run_dir>"
   ```
   — do not run the code-review orchestrator wake-up flow. Before the disputed loop, the switch is only recorded and Phase 4 reads it from the runner's JSON; during the disputed loop, resolve the remaining disputed issues starting with the current one (with «Проверка решения» and «под вопросом» if unsure).
7. Finish the run (optionally writing the final report via your file-write tool outside the repository and passing `--report-file "<report_file>"`) and print the concise Russian summary in chat:
   ```bash
   <runner> run finish --report-file "<report_file>" --run "<run_dir>"
   ```

## 7. Later

«Как там дизайн-ревью?» → relay the output of:

```bash
<runner> status --kind design-review
```

«Закрой вкладки дизайн-ревью» → relay the output of:

```bash
<runner> close --kind design-review
```

`close` refuses a run still in progress unless the user asks for `--force`, and must run in the herdr session where the run was launched. Outside git, `latest-design-review` is keyed by the exact workspace directory, so run `status` / `close` from that directory or pass `--run "<run_dir>"`.
