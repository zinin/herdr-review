---
name: review
description: Launch a multi-agent code review inside herdr — reviewers, an orchestrator and a fixer run as visible interactive agents in their own tabs. Use when the user asks for a herdr review, invokes /herdr-review:review, or wants the current branch reviewed by several models inside herdr. Requires HERDR_ENV=1.
---

# herdr-review: launch a review run

You are the launcher. You collect the parameters, call `herdr-review launch`, show its summary, and end your turn. You never wait for the review and never call `herdr-review run …` yourself — that is the orchestrator's job, in its own tab.

## 1. Preconditions

```bash
test "${HERDR_ENV:-}" = 1 && echo inside-herdr
```

If this prints nothing, tell the user «сессия не внутри herdr — запустите её в панели herdr» and stop.

Find the runner `<runner>` as a literal absolute path: `<plugin_root>/bin/herdr-review`, two levels up from the real path of this skill's `SKILL.md` directory (the path given for this skill in Antigravity's "Available skills" list, or the skill base directory in Claude Code). Always resolve it with one standalone `realpath "<skill_dir>/../../bin/herdr-review"` call: it also follows a symlinked skill directory (such as under `~/.agents/skills/`), which the path itself does not reveal. If that file does not exist, resolve `command -v herdr-review`. If neither exists, say so and stop. Substitute that literal path directly into every command below without quotes (quote it only if the path contains spaces or shell metacharacters) — never rely on a shell variable persisting across tool calls.

When `BypassSandbox` is available on the shell tool (Antigravity's terminal sandbox), pass `BypassSandbox: true` from the first call for checking or resolving `<runner>` (`test`, `realpath`, `command -v`) as well as every `<runner>` and `herdr` command — never treat a sandboxed check failure as a missing runner — and run each command directly without `$(...)`, backticks, redirections, or quotes around `<runner>` (unless it contains spaces or shell metacharacters) so `agy` prefix permission rules apply.

## 2. Read the config

```bash
<runner> profiles --json
```

Exit 1 → print its stderr to the user verbatim and stop. Never edit the config file: it is the user's.

## 3. Arguments

Recognise, in any order: `default` or another preset name from `presets`; `BASE_BRANCH=<ref>`; `autodecide`; `layout=tabs|grid`; `scope=auto|commits|worktree`; `reviewers=a,b,c`; `orchestrator=<profile>`; `fixer=<profile>`; `title=<text>`. Anything else is free text: use it as the description.

With a preset or an explicit `reviewers=` there are no questions.

## 4. Without a preset — ask

Use the host's question tool for all four questions: `AskUserQuestion` (Claude Code), `ask_user_question` (Grok), `ask_question` (Antigravity); on a host without one, ask in plain text and take the next message as the answer. Four questions, one at a time:

1. Reviewers — multi-select over the profile names from `profiles --json` (mark members of `presets.default.reviewers` with ★); paginate at most 4 options per page when the question tool caps options (such as Claude Code), or show all profiles in one list on hosts without a 4-option limit (such as Antigravity's `ask_question`). «Other» is not a profile: re-ask.
2. Orchestrator — single choice (★ = `presets.default.orchestrator`).
3. Fixer — single choice (★ = `presets.default.fixer`).
4. Autodecide — «да / нет» (default from `settings.autodecide`).

With a single profile in `profiles --json` there is nothing to choose, and the question tools need at least two options: skip questions 1–3, use that profile as reviewer, orchestrator and fixer, say so, and ask only question 4.

## 5. Description, plan and the working tree

If you know from this session what was implemented, pass `--description "<one or two sentences>"`. If a plan or spec exists for this work, pass it with `--plan`: a file path, or free text — `git show <sha>:<path>` when the plan lives only in git history, and the user's rulings from earlier review rounds (decisions not to re-raise). Do not invent either; omit what you do not know.

Never ask the user about untracked or uncommitted files, and never hide them (no `.git/info/exclude`, no stash, no commit). `launch` decides what the change is — the branch's commits, or the working tree when nothing is committed — keeps everything uncommitted out of a review of the commits, and says so in its summary. Pass `--scope worktree` only when the user asked to review uncommitted work.

## 6. Launch

```bash
<runner> launch --preset default --title "<title>" --description "…"
```

Compose the flags from the answers: `--preset <name>`, or `--reviewers a,b,c --orchestrator x --fixer y`; `--base` only when `BASE_BRANCH=` was given; `--scope` only when `scope=` was given or the user asked to review uncommitted work; `--autodecide` only when chosen, `--no-autodecide` when the user said no; `--layout` when given; `--plan` when a plan is known; `--title "<title>"` using `title=<text>` if given or otherwise a concise 1–3 word plain semantic title derived from the plan, description, or session context (short plain text free of quotes, backticks, `$`, `:`, and shell metacharacters, e.g. `tab-names`, `auth-retry`, or a short Russian phrase matching the session — omit only if no clear topic is known so the runner falls back automatically).

`launch` typically takes 15–60 s (an `agy` orchestrator can take longer if it is slow to finish startup or needs a single retry): if the shell tool moves it to the background (e.g., after 10 s in Antigravity), wait for its completion notification without polling, timers, or reporting early, then handle the exit code below.

Exit 0 → show the summary as printed (run dir, orchestrator agent, scope, `herdr agent focus <name>`, `herdr-review status latest`) and end your turn.

Exit 1 → show stderr verbatim. Two cases you can help with:

- «failed to start … Tab … is left open»: the message says why. The runner answers the trust dialogs of Claude Code, Codex and Grok by itself and never answers Claude Code's MCP approval dialog, its dialog for a directory passed with `--add-dir`, or `agy`'s trust or login screens — the message then says what to fix. For any other screen (a dialog you do not recognise) run `herdr agent read <name> --source visible --lines 60`, show the error and that screen verbatim, and stop: never press keys in that tab and never ask the user which answer to give.
- «did not start working … Re-prompt by hand»: run the printed `herdr agent prompt …` once. If it stalls again, report and stop. An agy orchestrator's error prints no such command: show it verbatim and stop; never send an agy orchestrator a prompt with `herdr agent prompt`, which could approve a dialog herdr does not see.

## 7. Later

«Как там ревью?» → `<runner> status --run latest`, relay the output. `latest` is resolved per repository: run it from the repository under review, or pass that run's directory as `--run`. The orchestrator's tab is `rv <тема>: orch` (reviewer and fixer tabs use `rv <тема>: <профиль>` and `rv <тема>: fixer`); disputed issues are answered in the orchestrator's tab.

«Ревью закончилось» / «проверь итоги ревью и закрой вкладки» → use `/herdr-review:done` to audit what the orchestrator and fixer did against this session's context and git diff and close the finished run's tabs.

«Закрой вкладки ревью» → `<runner> close --run latest`, relay the output. It refuses a run that is still in progress; pass `--force` only when the user asks for it. It also refuses outside the herdr session the run was launched in; your own pane, where you launched it, is in that session. After a failed launch `latest` still points at the previous run: pass the `Run directory:` from the launch error instead.
