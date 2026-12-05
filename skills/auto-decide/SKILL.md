---
name: auto-decide
description: Switch a running herdr-review review to automatic decisions — the orchestrator stops asking about disputed issues one by one and decides the rest itself, with a self-check. Use when the user says «дальше решай сам», invokes /herdr-review:auto-decide, or no longer wants to answer the orchestrator. Requires a run in progress.
---

# herdr-review: switch a run to automatic decisions

The orchestrator asks the user about every disputed issue when the run was launched without
`--autodecide`. This skill flips that for the rest of the run. The switch is one-way and covers
both disputed issues and the drift question.

## 1. Preconditions

```bash
test "${HERDR_ENV:-}" = 1 && echo inside-herdr
```

Nothing printed → «сессия не внутри herdr — запустите её в панели herdr», stop.

Find the runner `<runner>` as a literal absolute path: `<plugin_root>/bin/herdr-review`, two levels up from the real path of this skill's `SKILL.md` directory (the path given for this skill in Antigravity's "Available skills" list, or the skill base directory in Claude Code). Always resolve it with one standalone `realpath "<skill_dir>/../../bin/herdr-review"` call: it also follows a symlinked skill directory (such as under `~/.agents/skills/`), which the path itself does not reveal. If that file does not exist, resolve `command -v herdr-review`. Neither exists → say so and stop. Substitute that literal path directly into every command below without quotes (quote it only if the path contains spaces or shell metacharacters) — never rely on a shell variable persisting across tool calls.

When `BypassSandbox` is available on the shell tool (Antigravity's terminal sandbox), pass `BypassSandbox: true` from the first call for checking or resolving `<runner>` (`test`, `realpath`, `command -v`) as well as every `<runner>` and `herdr` command — never treat a sandboxed check failure as a missing runner — and run each command directly without `$(...)`, backticks, redirections, or quotes around `<runner>` (unless it contains spaces or shell metacharacters) so `agy` prefix permission rules apply.

## 2. Find the run

If this session is the caller of a `/herdr-review:design-review` run that is not finished (it loaded that run's `caller.md`), do not look up a code review: run `<runner> run autodecide --run "<run_dir>"` on that design-review run, tell the user «режим переключён на автоматический», and stop.

```bash
<runner> status --kind review --json
```

Without `--run`, `status --kind review` checks `HERDR_REVIEW_RUN` (when it points to a code review) and otherwise resolves `latest` per repository, so run this from the repository under review; if the user names a run directory, pass `--run "<dir>"` instead. Exit 1 → show stderr verbatim and stop; «no runs of kind review for this workspace» usually means you are standing in the wrong checkout.

From the JSON take `run_dir`, `run_id`, `phase`, `autodecide`, `waiting_for_user` and
`orchestrator.name`. `phase: finished` → tell the user the run is already over and stop.

## 3. Flip the mode

```bash
<runner> run autodecide --run "<run_dir>"
```

Exit 1 → show stderr and stop. The JSON answers `was`: `false` means you switched it, `true` means
it was already automatic.

## 4. Tell the orchestrator — do not skip this

When step 3's JSON carries `"orchestrator_confirm": true`, do not run the command below: the orchestrator (agy)
waits on a confirmation dialog in its tab, and a typed message could approve it. Tell the user «режим переключён;
оркестратор ждёт подтверждения в своей вкладке — ответьте там, новый режим он увидит на следующем вызове runner»,
and go to step 5.

The orchestrator does not poll its run state. When it is waiting for an answer it has ended its
turn, so nothing happens until something writes into its pane:

```bash
herdr agent prompt "<orchestrator.name>" "Режим прогона переключён на автоматический. Дальше решай всё сам, включая замечание, о котором спрашиваешь сейчас: разбор, «Проверка решения», пометка «под вопросом», если решение не устояло, правки через фиксера. Ко мне больше не обращайся, иди до конца Phase 6." --wait --until working --timeout 30000
```

If this command moves to the background (e.g., after 10 s in Antigravity), wait for its completion
notification without polling or timers before moving to step 5. Failed with `agent_not_found` → the
orchestrator is gone; say so, and note that the mode is still recorded for `status`.

## 5. Report

Print: run id, «режим переключён на автоматический» (or «уже был автоматическим»), the
orchestrator's tab, and `<runner> status --run <run_dir>` for watching. Then end your turn — the
orchestrator drives the rest.
