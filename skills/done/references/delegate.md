# Delegation audit protocol (`run_kind == "delegate"`)

Loaded by `skills/done/SKILL.md` step 4 after resolving `run_dir` via `<runner> report`. Execute steps D1–D4 below, then hand off to `skills/done/SKILL.md` steps 5 and 6. Always pass the exact resolved `run_dir` from step 3 to every `<runner>` command — never `latest` — and pass `BypassSandbox: true` when available. Never invoke `herdr` directly and never read `<run_dir>/docs/...` or any file inside `~/.local/state/herdr-review/runs/...` directly with file tools. Until the user confirms the summary in step 6, never edit files and never run mutating git commands (`add`, `commit`, `revert`, `checkout`, `restore`, `switch`, `stash`, `reset`, `clean`).

## D1. Phase gate

From the JSON returned in step 3, extract `run_dir`, `run_id`, `tab_title`, `repo`, `is_git`, `branch`, `head`, `mode`, `skill`, `phase`, `waiting_for_user`, `abort_reason`, `finished_at`, `closed_at`, `caller_is_run_tab`, `commits`, `uncommitted_paths`, `docs`, `agents`, and `artifacts`. Note the worker record in `agents` (`profile`, `state`, `reason`, `background`, and `tab_label`, falling back to `dl-<run_id>: <profile>` if `tab_label` is absent). Always pass this exact resolved `run_dir` in every subsequent `<runner>` command — never `latest`.

- If `phase == "starting"`: **do NOT call `close`**. Report `run_id`, `tab_title` (if present), and `phase`, then stop.
- If `phase` is `"failed"` or `"aborted"`: **do NOT call `close`**. Show the agent's `reason` and/or `abort_reason` (and print `report.md` via `<runner> report --run "<run_dir>"` if `artifacts.report` is present), tell the user the tab was left open for inspection, print `<runner> close --run "<run_dir>"`, and stop.
- If `phase == "delegated"`: check live state via `<runner> status` (read-only; never call `herdr` directly):

```bash
<runner> status --run "<run_dir>" --json
```

  Inspect the delegate worker's live `state` (`agents[*].state`), `reason`, `background`, and `waiting_for_user`:
  - **Check `gone` first** (even when `waiting_for_user` is `true`, a dead agent is no longer waiting in its tab):
    - If live `state` is `gone`, **OR** (`state` is `idle` or `done` AND `waiting_for_user` is `false`):
      - **Do NOT call `close` yet and do NOT call `run finish` yet.**
      - If `is_git` is `true` and `head` is non-null, you may optionally run one read-only log command to show how many commits landed:

```bash
git -C "<repo>" log --oneline --first-parent --no-color --no-show-signature <head>..HEAD
```

      - Ask the user in plain Russian text and end your turn: explain that `run finish` was not called while the agent is `<state>` (noting `reason` if another agent runs in its pane), and ask whether to mark the delegation finished (`run finish`), audit the result, and close the tab (or leave the tab open if `no-close` / `keep-open` was requested, `caller_is_run_tab` is `true`, or `reason` is `"another agent runs in its pane"`).
      - Only after an explicit **yes** from the user → run the `<runner> status` command above once more, since the user may have resumed the agent while the question was open. If `phase` is no longer `delegated`, start this gate again with a fresh `<runner> report --run "<run_dir>" --json`. If the worker's live `state` is now `working`, `starting`, `prompt_stalled`, `blocked`, `blocked-start` or `unknown`, or `waiting_for_user` is `true` on a live agent, do NOT run `run finish`: report that state and stop, leaving the run unchanged. Otherwise run:

```bash
<runner> run finish --run "<run_dir>"
```

        - If `run finish` exits non-zero (e.g., a race where the agent called `run finish` itself meanwhile), re-fetch `<runner> report --run "<run_dir>" --json` once: if `phase == "finished"`, continue to step D2; otherwise report the error verbatim and stop without calling `close`.
        - On successful `run finish`, re-fetch `<runner> report --run "<run_dir>" --json` (so `phase`, `commits`, `finished_at`, and `artifacts` reflect the finished run) and proceed to step D2.
      - On **no** / refusal → stop without changes (do NOT call `run finish` or `close`).
    - Otherwise (live `state` is `working`, `starting`, `prompt_stalled`, `blocked`, `blocked-start`, or `unknown`, **OR** `waiting_for_user` is `true` on a live agent): **do NOT call `close`**. Report `run_id`, `tab_title` (if present), `phase`, live `state`, `background` / `reason`, `waiting_for_user`, and the worker tab label (`tab_label`, falling back to `dl-<run_id>: <profile>`), then stop.
- Only when `phase == "finished"` → continue to step D2 (step D3 still checks live status before closing).
- For any other unexpected `phase`: **do NOT call `close`**, report `run_id` and `phase`, and stop.

## D2. Fetch artifacts and inspect workspace / git state (read-only)

Read all run artifacts strictly through `<runner> report --run "<run_dir>"` — never read `<run_dir>/docs/...` or any file inside `~/.local/state/herdr-review/runs/...` directly with file tools.

- **Completion report:** if `artifacts.report` is present, read `report.md`:

```bash
<runner> report --run "<run_dir>"
```

  If `artifacts.report` is absent, explicitly note in the audit that `report.md` is missing (legacy run, manual `run finish`, or write blocked by harness permissions) and audit from git/workspace state plus the plan.

- **Plan, design, context, and instructions:** read the plan (and design/context/instructions as needed) to verify every task was covered:
  - **In-repo documents** (`docs.plan.canonical` with `docs.plan.staged` equal to `false`, or any optional role — `design`, `context`, `instructions` — with `staged: false` and `original` inside `<repo>`):
    - For an in-repo plan when `is_git` is `true` and `head` is non-null (and `HEAD` exists), **first** check whether the delegate modified the plan file itself (such as deleting or rewriting tasks):

```bash
git -C "<repo>" --literal-pathspecs diff <head> -- "<plan>"
```

      It compares the launch commit with the working tree, so uncommitted edits to the plan show as well as committed ones. When `uncommitted_paths` covers `<plan>` (modified or untracked at launch), its text at launch was not recorded: the diff then mixes in the user's own earlier edits, or shows nothing for an untracked file; state that limit in step D4. Surface any edits to the plan explicitly in the audit; then read the plan and any in-repo `design` / `context` / `instructions` files from `<repo>`.
  - **External or staged documents** (`artifacts.plan`, `artifacts.design`, `artifacts.context`, `artifacts.instructions` present in `artifacts`): read strictly via `<runner> report` — never read `<run_dir>/docs/...` directly (fetch only the roles present):

```bash
<runner> report --run "<run_dir>" --artifact plan
<runner> report --run "<run_dir>" --artifact design
<runner> report --run "<run_dir>" --artifact context
<runner> report --run "<run_dir>" --artifact instructions
```

  - **Lost-context recovery (`/clear` or compaction):** if this session has no prior task context, fetch `artifacts.handoff` when present:

```bash
<runner> report --run "<run_dir>" --artifact handoff
```

    along with any present staged `plan`, `design`, `context`, and `instructions` artifacts via `<runner> report`, and state explicitly in step D4 that prior session context was absent so the audit was checked against the plan and handoff artifacts.

- **When `is_git` is `true` (always pass `-C "<repo>"`, strictly read-only until confirmation in step 6):**
  - First check whether `HEAD` exists (handles unborn branches where `head` is `null`):

```bash
git -C "<repo>" rev-parse --verify HEAD
```

  - **When `HEAD` exists:**
    - Check current branch against `branch` (flag any unexpected branch switch) and, when `head` is non-null, check ancestry (flag any branch rewrite/rebase):

```bash
git -C "<repo>" rev-parse --abbrev-ref HEAD
git -C "<repo>" merge-base --is-ancestor <head> HEAD
```

    - **Commit attribution:** `commits` holds the entire `<head>..HEAD` range recorded by `run finish` (or `HEAD` commits when `head` was `null`) and may include commits the user made while the delegation ran. Cross-check each hash in `commits` against the «Коммиты» section of `report.md` (matching by hash prefix):
      - Classify hashes in `commits` not listed in `report.md` as «другие коммиты за время делегирования (не указаны в report.md)» — do **not** count them as delegate commits and do **not** flag their overlap with `uncommitted_paths` as a delegate violation (note neutrally as likely user commits).
      - When `report.md` is absent, explicitly state that commit authorship cannot be cleanly separated from user commits made during the run.
    - Inspect each hash in `commits` and read commit diffs relevant to plan tasks and session decisions:

```bash
git -C "<repo>" -c core.quotePath=false show --no-color --no-show-signature --name-status <hash>
git -C "<repo>" show --no-color --no-show-signature <hash>
```

    - When `branch` and ancestry hold (or `head` is `null` and `branch` holds), check for post-delegation commits and working-tree diff:

```bash
git -C "<repo>" log --oneline --first-parent --no-color --no-show-signature <head>..HEAD
git -C "<repo>" diff HEAD --stat
```

      (when `head` is `null`, use `git -C "<repo>" log --oneline --first-parent --no-color --no-show-signature HEAD`). Separate any commit in that range **not** in `commits` as «после делегирования» — never attribute it to the delegate.
  - **When `HEAD` is still unborn** (no commits exist in the repo yet): verify the unborn branch name against `branch` and skip `show`, `log`, and `diff HEAD`:

```bash
git -C "<repo>" symbolic-ref --short HEAD
```

  - **Always inspect working-tree status** (both valid `HEAD` and unborn `HEAD`):

```bash
git -C "<repo>" -c core.quotePath=false status --short --untracked-files=normal
```

    Compare against `uncommitted_paths` from launch: flag new uncommitted edits/untracked files left behind, any delegate-attributed commit touching `uncommitted_paths` (an entry ending in `/` covers every path under it), and any completion-boundary violation (such as `docs/superpowers/` removed, or unexpected merge/push/branch-deletion signs). For any new untracked (`??`) file relevant to the plan or `report.md`, read it directly inside `<repo>`.

- **When `is_git` is `false` (non-git workspace):** skip all `git` commands, inspect the files named by `report.md` and the plan directly under `<repo>`, and state clearly in the audit that git history is unavailable.

## D3. Close the delegated tab (safe guards)

- If `no-close` / `keep-open` (or «не закрывай вкладки») was requested → skip `close` and note that the tab was left open as requested.
- Else if `closed_at` is already non-null → skip `close` and note that the tab was already closed at `closed_at`.
- Else if `caller_is_run_tab` is `true` → skip `close` (`/herdr-review:done` was invoked from inside the delegated tab itself); deliver the full audit and note that the tab was left open so the caller session is not terminated.
- Otherwise, **before** calling `close`, check live agent state via `<runner> status` (which overlays live state on unclosed `finished` delegates):

```bash
<runner> status --run "<run_dir>" --json
```

  - If live `state` is `working`, `starting`, `prompt_stalled`, `blocked`, `blocked-start`, or `unknown`, **OR** live `reason` is `"another agent runs in its pane"` even when live `state` is `idle` or `done` (the user resumed working in the delegated tab after `run finish`, started another agent in its pane, or herdr did not answer; `reason` names the last two): **do NOT call `close`**; deliver the full audit and note clearly in Part 1 why the tab was left open (the agent is currently `<state>`, or another agent runs in the delegate's pane).
  - Only when live `state` is `idle`, `done`, or `gone` **and** `reason` is not `"another agent runs in its pane"` (or when live overlay is unavailable while `phase == "finished"`): run:

```bash
<runner> close --run "<run_dir>" --json
```

    Always pass the exact resolved `run_dir` from step 3 (never `latest`) and never pass `--force`. Parse `closed`, `already_closed`, `left_open`, and `failed`. If `close` exits non-zero (e.g., wrong herdr session or non-empty `failed`), do **not** drop the audit — surface the error and `failed` entries verbatim in step D4.

## D4. Deliver the critical audit in Russian

Do not parrot `report.md`. Compare every plan task, decision, and actual git/workspace change against **this session's context** (goals, design, contracts, settled decisions, non-goals) AND against the plan. Address any extra focus or question from step 2 directly.

The reply has three parts, in Russian:

1. **Итог и вкладка:** `run_id`, `tab_title` (если есть), режим (`subagent` / `native`), ветка (или «не git», либо пометка об unborn `HEAD`), число коммитов делегирования (с оговоркой об авторстве без `report.md`; отдельно — «другие коммиты за время делегирования (не указаны в report.md)» и «после делегирования», если есть), статус закрытия вкладки (`closed`, `already_closed`, `left_open`, `closed_at`, оставлена открытой по просьбе `keep-open`, оставлена открытой из-за вызова из вкладки самого делегата (`caller_is_run_tab`), оставлена открытой из-за активного агента `<state>` или другого агента в панели делегата, или ошибка `close` дословно).
2. **Оценка выполнения плана** — only what asks nothing of the user:
   - Коротко: что выполнено по плану и итоги проверок/тестов.
   - **Предупреждения** (только пункты, не требующие решения пользователя): отсутствующий `report.md`, незакоммиченные остатки / файлы из живого `git status` (включая незакоммиченные удаления `docs/superpowers/`), пересечения коммитов делегата с `uncommitted_paths`, смена или перезапись ветки, правки плана в репозитории, не меняющие объём задач (например, отметки выполнения), и невосстановимые нарушения границ завершения (признаки merge/push или удаления ветки). Правки плана, меняющие/удаляющие задачи, и закоммиченные удаления `docs/superpowers/`, которые можно безопасно восстановить в шаге 6, выносятся только в вопросы шага 5.
   - **Без вопросов:** обоснованно отложенные мелочи (если не требуют действий).
3. **Первый вопрос:** «Вопросов: <N>» and, in the same message, question 1 in the format of `SKILL.md` step 5 (omitting `(замечание #<n>)`). If `N == 0`, state plainly that the implementation matches the plan and session context (when it does) and there is nothing to decide, and stop.

Leave out of parts 1 and 2 everything that needs the user's decision, and never list the questions: each one is raised only in `SKILL.md` step 5.

**What qualifies as an open question (`delegate`):** one decision per question:
- A missed, incomplete, or skipped plan task (including a task deleted or altered inside an in-repo plan);
- Divergence from design, architecture, contract, or settled session rulings;
- Deferred Minor findings, missing tests, or questionable shortcuts worth fixing now;
- A **committed** completion-boundary violation that `SKILL.md` step 6 can safely fix (e.g., `docs/superpowers/` deleted in a delegate commit → restore byte-for-byte via `git -C "<repo>" --literal-pathspecs restore --worktree --source=<commit>^ -- "<path>"` + safe `add`/`commit` when absent from disk and live `git status`).
- **Not open questions by themselves (report as warnings in Part 2 instead):** unexplained uncommitted edits/untracked files left behind in live `git status`, or uncommitted deletions of `docs/superpowers/` — because `SKILL.md` step 6 strictly protects every live `git status` path and never commits or discards them. Ask about an uncommitted file only if you doubt specific code lines in it (and step 6 will edit only those lines and leave the file uncommitted).

When there is at least one open question, continue directly with `SKILL.md` steps 5 and 6.
