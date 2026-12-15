# Code-review audit protocol (`run_kind == "review"`)

Loaded by `skills/done/SKILL.md` step 4 after resolving `run_dir` via `<runner> report`. Execute steps R1–R4 below, then hand off to `skills/done/SKILL.md` steps 5 and 6. Always pass the exact resolved `run_dir` from step 3 to every `<runner>` command — never `latest` — and pass `BypassSandbox: true` when available. Never invoke `herdr` directly and never read files inside `~/.local/state/herdr-review/runs/...` directly with file tools. Until the user confirms the summary in step 6, never edit files and never run mutating git commands (`add`, `commit`, `revert`, `checkout`, `restore`, `switch`, `stash`, `reset`, `clean`).

## R1. Phase gate

From the JSON returned in step 3, extract `run_dir`, `run_id`, `tab_title`, `repo`, `phase`, `scope`, `branch`, `head`, `merge_base`, `waiting_for_user`, `abort_reason`, `finished_at`, `closed_at`, `caller_is_run_tab`, `decisions_expected`, `commits`, `uncommitted_paths`, `drift`, `drift_status`, `description`, `plan`, `agents`, `orchestrator`, and `artifacts`. Always pass this exact resolved `run_dir` in every subsequent `<runner>` command — never `latest`.

- If `phase` is in progress (`starting`, `reviewing`, `aggregating`, `fixing`, `disputed`): **do NOT call `close`**. Report `run_id`, `tab_title` (if present), `phase`, agent states, and whether `waiting_for_user` is true (pointing to the orchestrator tab using `orchestrator.tab_label`, falling back to `rv-<run_id>: orch`), then stop.
- If `phase == "aborted"`: **do NOT call `close`**. Show `abort_reason` (and print `report.md` via `<runner> report --run "<run_dir>"` if `artifacts.report` is present), tell the user tabs were left open for inspection, print `<runner> close --run "<run_dir>"`, and stop.
- Only when `phase == "finished"` → continue to step R2 (for any other unexpected `phase`, **do NOT call `close`**, report `run_id` and `phase`, and stop).

**Notification race:** `run finish` sends the completion notification slightly before the orchestrator finishes printing the report or appending `exclusive_stopped` to `report.md`. If `artifacts.report` is missing right after `finished_at`, re-check `<runner> report --run "<run_dir>" --json` once before concluding the report is absent or closing tabs.

## R2. Fetch artifacts and inspect actual git state (read-only)

Read all run artifacts strictly through `<runner> report --run "<run_dir>"` — never read files inside `~/.local/state/herdr-review/runs/...` directly with file tools. Fetch only the artifacts present (non-null / non-empty) in `artifacts`, one command per call:

```bash
<runner> report --run "<run_dir>"
<runner> report --run "<run_dir>" --artifact issues
<runner> report --run "<run_dir>" --artifact decisions
<runner> report --run "<run_dir>" --artifact fix-reports
<runner> report --run "<run_dir>" --artifact fix-tasks
```

- Always read `fix-tasks` when `artifacts.fix_tasks` is non-empty: it gives the exact compact instructions and decisions handed to the fixer — both for legacy runs where `decisions_expected` is `false` and for cross-checking `decisions.md` against what the fixer actually received. Task files of the oldest runs lack the `## Files changed during the review` heading and come back whole (several KB each), so expect larger output and, when the host truncates it, re-fetch item by item as the next bullet says.
- If any multi-item output (`fix-reports` or `fix-tasks`) is truncated by the host, re-fetch individual items by `<id>` from `artifacts.fix_reports` / `artifacts.fix_tasks`:

```bash
<runner> report --run "<run_dir>" --artifact fix-report:<id>
<runner> report --run "<run_dir>" --artifact fix-task:<id>
```

- If this session has no prior task context (e.g., after `/clear` or compaction) and `artifacts.plan` is present, fetch the staged plan:

```bash
<runner> report --run "<run_dir>" --artifact plan
```

**Selective single-reviewer reads (only when warranted):** never load all reviews unconditionally. Only if a `DISMISSED` item looks suspicious against this session's context, or an entry in `issues` / `decisions` looks ambiguous or incomplete, check the `Found by` column in `issues.md` and `artifacts.reviews` (`collected: true`) and fetch only the relevant reviewer profile(s):

```bash
<runner> report --run "<run_dir>" --review "<profile>"
```

**Verify actual git changes (read-only):** always pass `-C "<repo>"` to every `git` command (an explicit `--run` may target another repository). Until the user confirms the summary in step 6, never edit files and never run mutating git commands (`add`, `commit`, `revert`, `checkout`, `restore`, `switch`, `stash`, `reset`, `clean`). Let `<start_ref>` be `head` if non-null, else `merge_base`.

- **In `commits` scope, for a legacy run whose `scope` is `null`, and in any scope whenever `commits` is non-empty:**
  - `scope: null` means a run launched before the `scope` field existed (plugin 0.2.0) or whose `run.json` is unreadable: say so in the audit. Such runs reviewed the live working tree and their fixer committed its fixes, so apply both this branch (with `<start_ref>` = `merge_base`, as already defined when `head` is null) and the working-tree branch below.
  - In `worktree` scope with a non-empty `commits`: the fixer commits nothing in this scope, so report every such hash as a commit made during the run that git cannot attribute (the user's own, or the fixer breaking the scope rule), and flag one that `report` / `fix-reports` attribute to the fixer as a scope violation.
  - `commits` holds the full `<start_ref>..HEAD` commit range recorded by `run finish` (unless the branch was switched or rewritten), so it can include commits the user made while the review was running. Cross-check each hash in `commits` against the individual `fix-reports` (matching by hash prefix, since `commits` stores abbreviated hashes) before attributing or counting it as a fixer commit; classify any remaining hash in `commits` that no fixer report names as «другие коммиты за время прогона (не фиксер)» — never count it as a fixer commit and never flag it as a fixer `uncommitted_paths` violation.
  - Inspect each hash listed in `commits`:

```bash
git -C "<repo>" -c core.quotePath=false show --no-color --no-show-signature --name-status <hash>
git -C "<repo>" show --no-color --no-show-signature <hash>
```

  - Verify whether `branch` is still checked out and `<start_ref>` is still an ancestor of `HEAD`:

```bash
git -C "<repo>" rev-parse --abbrev-ref HEAD
git -C "<repo>" merge-base --is-ancestor <start_ref> HEAD
```

    When both hold, also check:

```bash
git -C "<repo>" log --oneline --first-parent --no-color --no-show-signature <start_ref>..HEAD
```

    Any commit in that range **not** in `commits` must be listed separately as «после прогона (не фиксер)» — never attributed to the fixer.
  - Check that no fixer-attributed commit touched any path in `uncommitted_paths` (an entry ending in `/` is an untracked directory and covers every path under it), alongside checking `drift` and `drift_status`. For other commits in `commits` not named in `fix-reports`, note any overlap with `uncommitted_paths` neutrally as likely user commits rather than a fixer violation.

- **In `worktree` scope, for a legacy run whose `scope` is `null`, or whenever `report` / `fix-reports` note `applied, not committed` / «применено, не закоммичено»:**
  - Start with `status --short` and `diff HEAD --stat` (using `HEAD` so staged hunks are included), then inspect `diff HEAD` only for the paths named in `issues` / `fix-tasks` / `fix-reports`:

```bash
git -C "<repo>" -c core.quotePath=false status --short --untracked-files=normal
git -C "<repo>" diff HEAD --stat
git -C "<repo>" diff HEAD -- <paths>
```

  - For any new untracked (`??`) file shown by `status --short` and named in `issues` / `fix-tasks` / `fix-reports`, read that file directly in `<repo>`.
  - Explicitly tell the user that in `worktree` or uncommitted-fix mode the fixer's edits live alongside the user's own uncommitted work and cannot be cleanly attributed from `git diff HEAD` alone — never claim «фиксер изменил X» based solely on an uncommitted diff.

## R3. Close the finished run's tabs

- If `no-close` / `keep-open` (or «не закрывай вкладки») was requested → skip `close` and note that tabs were left open as requested.
- Else if `closed_at` is already non-null → skip `close` and note that tabs were already closed at `closed_at`.
- Else if `caller_is_run_tab` is `true` → skip `close` (`/herdr-review:done` was invoked from inside a tab belonging to this run) and note in step R4 that tabs were left open so the caller session is not terminated.
- Else run:

```bash
<runner> close --run "<run_dir>" --json
```

Always pass the exact resolved `run_dir` from step 3 (never `latest`) and never pass `--force`. Parse `closed`, `already_closed`, `left_open`, `failed`, `exclusive_stopped`, and `exclusive_stopped_while_closing`. If `close` exits non-zero (e.g., wrong herdr session or non-empty `failed`), do **not** drop the audit — surface the error and `failed` entries verbatim in step R4.

## R4. Deliver the critical audit in Russian

Do not parrot `report.md`. Compare every notable orchestrator and fixer action against **this session's context** (requirements, architectural choices, non-goals, user preferences discussed earlier in this session) AND against the actual git diff. If this session has no prior task context (e.g., after `/clear` or compaction), say so explicitly and audit against `description` and `plan` instead. Address any extra focus or question from step 2 directly.

The reply has three parts, in Russian:

1. **Итог и вкладки:** `run_id`, `tab_title` (если есть), ветка, объём (`commits` / `worktree` / без `scope` — прогон старше этого поля), количество коммитов фиксера (подтверждённых по `fix-reports`; отдельно — «другие коммиты за время прогона (не фиксер)» и «после прогона (не фиксер)», если есть) и/или незакоммиченных правок (с оговоркой про невозможность чистого разделения в `worktree`/незакоммиченном режиме), статус закрытия вкладок herdr (`closed`, `already_closed`, `left_open`, `exclusive_stopped`, `exclusive_stopped_while_closing`, оставлены открытыми по просьбе, оставлены открытыми из-за вызова из вкладки самого прогона (`caller_is_run_tab`), уже закрыты в `closed_at`, или ошибка `close` дословно).
2. **Оценка действий оркестратора и фиксера** — only what asks nothing of the user:
   - Коротко: что исправлено по делу (без дословного переписывания таблицы `report.md`).
   - **Предупреждения:** упавшие ревьюеры (`failed`/`gone`), `drift`, `exclusive_stopped`, отсутствующий `decisions.md` при `decisions_expected: true` и наличии спорных пунктов, любые пересечения коммитов фиксера с `uncommitted_paths`.
   - **Незакоммиченные исправления:** «применено, не закоммичено» — перечислить с путями и причиной (в `worktree` так остаётся каждое исправление, коммит за пользователем).
   - **Пропущенные исправления:** `skipped` («не применено»), о которых нет вопроса, — с причиной фиксера и тем, почему доделывать не нужно.
3. **Первый вопрос:** «Вопросов: <N>» and, in the same message, question 1 in the format of `SKILL.md` step 5. No open questions → say directly that there is nothing to decide (and that everything agrees with this session's context, when it does), and stop.

Leave out of parts 1 and 2 everything that needs the user's decision, and never list the questions: each one is raised only in `SKILL.md` step 5.

**What qualifies as an open question (`review`):** anything worth confirming, reverting, or redoing, one decision per question:
- An AUTO or DISPUTED decision (especially under `autodecide`) that goes against what was intended or agreed here, changes the contract, the architecture or the task boundaries, adds needless refactoring, or differs between `decisions.md`, `fix-tasks` and the real diff;
- A suspicious `DISMISSED` item (the reviewer may be right);
- An item «под вопросом», deferred by «стоп» or never sorted out;
- A `skipped` fix still worth doing.
- «Применено, не закоммичено» is not a question by itself (a `worktree` run leaves every fix so): ask about such a fix only when you doubt the fix.

When there is at least one open question, continue directly with `SKILL.md` steps 5 and 6.
