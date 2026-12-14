---
name: done
description: Audit a finished herdr-review code review against this session's context and actual git changes, report discrepancies, walk through open questions one at a time, and close its remaining herdr tabs. Use when the user invokes /herdr-review:done, says «ревью закончилось», «проверь итоги ревью и закрой вкладки», or «посмотри что сделал оркестратор». For a plain request to only close tabs without auditing results (e.g. «Закрой вкладки ревью»), use herdr-review close (see the review skill), not this skill. Requires HERDR_ENV=1.
---

# herdr-review: audit a finished review and close its tabs

You are the calling session where the task was designed and implemented. You hold the full task context (goals, settled decisions, architecture, non-goals, scope boundaries) that the orchestrator did not see directly. Your job is a read-only audit plus safe tab cleanup, then the user's decisions: fetch the finished review's artifacts via `<runner> report`, inspect the actual git commits or working-tree diff, critically check every orchestrator and fixer decision against this session's context, close the finished run's herdr tabs (unless asked not to), report your findings in Russian, walk through the open questions one at a time, and apply what the user decided. The repository stays untouched until the user confirms the summary (step 9).

## 1. Preconditions

```bash
test "${HERDR_ENV:-}" = 1 && echo inside-herdr
```

Nothing printed → «сессия не внутри herdr — запустите её в панели herdr», stop.

Find the runner `<runner>` as a literal absolute path: `<plugin_root>/bin/herdr-review`, two levels up from the real path of this skill's `SKILL.md` directory (the path given for this skill in Antigravity's "Available skills" list, or the skill base directory in Claude Code). Always resolve it with one standalone `realpath "<skill_dir>/../../bin/herdr-review"` call: it also follows a symlinked skill directory (such as under `~/.agents/skills/`), which the path itself does not reveal. If that file does not exist, resolve `command -v herdr-review`. Neither exists → say so and stop. Substitute that literal path directly into every command below without quotes (quote it only if the path contains spaces or shell metacharacters) — never rely on a shell variable persisting across tool calls.

When `BypassSandbox` is available on the shell tool (Antigravity's terminal sandbox), pass `BypassSandbox: true` from the first call for checking or resolving `<runner>` (`test`, `realpath`, `command -v`) as well as every `<runner>` command (and `git -C "<repo>"` if `<repo>` is outside the current workspace) — never treat a sandboxed check failure as a missing runner — and run each command directly without `$(...)`, backticks, redirections, or quotes around `<runner>` (unless it contains spaces or shell metacharacters) so `agy` prefix permission rules apply.

## 2. Arguments

Recognise, in any order:

- An explicit run directory path → pass `--run "<dir>"` to `report` in step 3.
- `no-close`, `keep-open`, or Russian «не закрывай вкладки» → skip step 6 (`close`) and leave the tabs open.
- Any remaining free text → extra focus or question from the user to emphasize in the audit.

## 3. Fetch run metadata and artifact index

```bash
<runner> report --kind review --json
```

When the user gave an explicit run directory in step 2, pass `--run "<dir>"` instead:

```bash
<runner> report --run "<dir>" --kind review --json
```

Exit 1 → show stderr verbatim and stop («no runs of kind review for this workspace» usually means you are standing in the wrong checkout).

## 4. Phase gate

From the JSON extract `run_dir`, `run_id`, `repo`, `phase`, `scope`, `branch`, `head`, `merge_base`, `waiting_for_user`, `abort_reason`, `finished_at`, `closed_at`, `decisions_expected`, `commits`, `uncommitted_paths`, `drift`, `drift_status`, `description`, `plan`, `agents`, `orchestrator`, and `artifacts`. Always pass this exact resolved `run_dir` in every subsequent `<runner>` command — never `latest`.

- If `phase` is in progress (`starting`, `reviewing`, `aggregating`, `fixing`, `disputed`): **do NOT call `close`**. Report `run_id`, `phase`, agent states, and whether `waiting_for_user` is true (pointing to tab `rv-<run_id>: orch`), then stop.
- If `phase == "aborted"`: **do NOT call `close`**. Show `abort_reason` (and print `report.md` via `<runner> report --run "<run_dir>"` if `artifacts.report` is present), tell the user tabs were left open for inspection, print `<runner> close --run "<run_dir>"`, and stop.
- Only when `phase == "finished"` → continue to step 5 (for any other unexpected `phase`, **do NOT call `close`**, report `run_id` and `phase`, and stop).

**Notification race:** `run finish` sends the completion notification slightly before the orchestrator finishes printing the report or appending `exclusive_stopped` to `report.md`. If `artifacts.report` is missing right after `finished_at`, re-check `<runner> report --run "<run_dir>" --json` once before concluding the report is absent or closing tabs.

## 5. Fetch artifacts and inspect actual git state (read-only)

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

**Verify actual git changes (read-only):** always pass `-C "<repo>"` to every `git` command (an explicit `--run` may target another repository). Until the user confirms the summary, never edit files and never run mutating git commands (`add`, `commit`, `revert`, `checkout`, `restore`, `switch`, `stash`, `reset`, `clean`). Let `<start_ref>` be `head` if non-null, else `merge_base`.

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

## 6. Close the finished run's tabs

- If `no-close` / `keep-open` (or «не закрывай вкладки») was requested → skip `close` and note that tabs were left open as requested.
- Else if `closed_at` is already non-null → skip `close` and note that tabs were already closed at `closed_at`.
- Else run:

```bash
<runner> close --run "<run_dir>" --json
```

Always pass the exact resolved `run_dir` from step 3 (never `latest`) and never pass `--force`. Parse `closed`, `already_closed`, `left_open`, `failed`, `exclusive_stopped`, and `exclusive_stopped_while_closing`. If `close` exits non-zero (e.g., wrong herdr session or non-empty `failed`), do **not** drop the audit — surface the error and `failed` entries verbatim in step 7.

## 7. Deliver the critical audit in Russian

Do not parrot `report.md`. Compare every notable orchestrator and fixer action against **this session's context** (requirements, architectural choices, non-goals, user preferences discussed earlier in this session) AND against the actual git diff. If this session has no prior task context (e.g., after `/clear` or compaction), say so explicitly and audit against `description` and `plan` instead. Address any extra focus or question from step 2 directly.

The reply has three parts, in Russian:

1. **Итог и вкладки:** `run_id`, ветка, объём (`commits` / `worktree` / без `scope` — прогон старше этого поля), количество коммитов фиксера (подтверждённых по `fix-reports`; отдельно — «другие коммиты за время прогона (не фиксер)» и «после прогона (не фиксер)», если есть) и/или незакоммиченных правок (с оговоркой про невозможность чистого разделения в `worktree`/незакоммиченном режиме), статус закрытия вкладок herdr (`closed`, `already_closed`, `left_open`, `exclusive_stopped`, `exclusive_stopped_while_closing`, оставлены открытыми по просьбе, уже закрыты в `closed_at`, или ошибка `close` дословно).
2. **Оценка действий оркестратора и фиксера** — only what asks nothing of the user:
   - Коротко: что исправлено по делу (без дословного переписывания таблицы `report.md`).
   - **Предупреждения:** упавшие ревьюеры (`failed`/`gone`), `drift`, `exclusive_stopped`, отсутствующий `decisions.md` при `decisions_expected: true` и наличии спорных пунктов, любые пересечения коммитов фиксера с `uncommitted_paths`.
   - **Незакоммиченные исправления:** «применено, не закоммичено» — перечислить с путями и причиной (в `worktree` так остаётся каждое исправление, коммит за пользователем).
   - **Пропущенные исправления:** `skipped` («не применено»), о которых нет вопроса, — с причиной фиксера и тем, почему доделывать не нужно.
3. **Первый вопрос:** «Вопросов: <N>» and, in the same message, question 1 in the format of step 8. No open questions → say directly that there is nothing to decide (and that everything agrees with this session's context, when it does), and stop.

Leave out of parts 1 and 2 everything that needs the user's decision, and never list the questions: each one is raised only in step 8.

## 8. Walk through open questions one at a time

An open question is anything worth confirming, reverting or redoing, one decision per question: an AUTO or DISPUTED decision (especially under `autodecide`) that goes against what was intended or agreed here, changes the contract, the architecture or the task boundaries, adds needless refactoring, or differs between `decisions.md`, `fix-tasks` and the real diff; a suspicious `DISMISSED` item (the reviewer may be right); an item «под вопросом», deferred by «стоп» or never sorted out; a `skipped` fix still worth doing. «Применено, не закоммичено» is not a question by itself (a `worktree` run leaves every fix so): ask about such a fix only when you doubt the fix. Offer only variants step 9 can carry out: it never commits a file that holds the user's uncommitted work, commits nothing in a `worktree` run, and never pushes.

Each message carries exactly one question: the reply of step 7 ends with question 1, and every later message holds the next one. Never put more than one question in a message. Write it as plain text, not through the host's question tool, and end your turn after it.

```
Вопрос <i>/<N>: <название> (замечание #<n>)

О чём речь: <что сделано или отклонено, кем, где (файл, коммит) и почему это сомнительно>

Вариант A: <…>
  Плюсы: <…>  Минусы: <…>
Вариант B: <…>
  Плюсы: <…>  Минусы: <…>

Рекомендую <X>, потому что <…>

Уже решено: <по строке на решение или «пока ничего»>
Ответьте буквой, своим вариантом, «стоп» или «остальное по рекомендациям».
```

- The user understands the question without `report.md` or earlier messages: who decided (AUTO, `autodecide`, the user in the orchestrator's tab, the fixer), what exactly, where (file, commit), and why this session doubts it. `(замечание #<n>)` is only for an item of `issues.md`.
- At least two real variants (leaving it as is counts), each with pros and cons; recommend exactly one.

Answers:

- A variant letter or a variant of the user's own → record it and ask the next question.
- A variant of the user's own that step 9 cannot carry out (a push, a commit in a `worktree` run or of their own work) → say so and agree on one it can before you record it.
- A bare «да», «ок» or «согласен» takes the recommended variant.
- A request for clarification → answer it; the same question stays open.
- «стоп» → the current and remaining questions stay undecided; go to step 9.
- «остальное по рекомендациям» (also «дальше сам», «решай сам», or the same in English) → the current and remaining questions take the recommended variant; go to step 9. Here these phrases end this walkthrough: do not invoke `/herdr-review:auto-decide`, which steers a running review.
- When a decision settles or changes a later question, say so and update N.

## 9. Sum up, confirm, apply

After the last question (or «стоп»), sum up in Russian under «Изменю:», «Оставляю как есть:» and «Не решено:» (only the non-empty groups), one line per item. Each line is understandable on its own, so that an item taken by recommendation can be vetoed. In a `commits` or legacy `null` run, run item 1's `status` command first (it only reads) and end every «Изменю:» line that item 4 would leave uncommitted (a file of it holds the user's work, or it shares a file with such a decision) with «— останется незакоммиченным: <файл> с вашей работой»; item 1 runs it again after the yes. Nothing to change → say so and stop, without a confirmation question.

Otherwise close the summary with the question that matches the run's `scope`, in plain text, and end your turn:

- `commits` or a legacy `null` → «Внести эти правки и закоммитить?»
- `worktree`, or every «Изменю:» line marked «останется незакоммиченным» → «Внести эти правки без коммита?»

Only a yes applies anything: an amendment updates the summary, a question gets an answer, and you ask again. «Нет» or «отмена» → apply nothing, say so and stop.

After the yes:

1. Before any edit, run:

```bash
git -C "<repo>" rev-parse --abbrev-ref HEAD
git -C "<repo>" -c core.quotePath=false status --short --untracked-files=normal
```

   A branch other than the run's `branch` → stop and say so. When `branch` is `HEAD` (a review of a detached HEAD), also stop unless `git -C "<repo>" merge-base --is-ancestor <start_ref> HEAD` succeeds. Every path that `status` lists, and every one in `uncommitted_paths`, holds the user's work (an entry ending in `/` covers every path under it, and `old -> new` both paths).

2. Apply only what was decided, by editing files, and only under `<repo>` (not always the current directory). Undoing a fixer change undoes that change, not the whole commit that holds other fixes. The only git writes of this step are item 4's `add` and `commit`: no `revert`, `checkout`, `restore`, `stash`, `reset`, `clean`, `switch` or `commit -a`, which can commit before the checks or destroy the user's work. In a file that holds the user's work (item 1), keep their changes: edit only the decided lines, and never delete, move, rename or rewrite the whole file; a decision that cannot be applied that way stays unapplied: say why.
3. Run the project's checks in `<repo>` through the build queue, so that they take turns with any review running on this machine:

```bash
<runner> exclusive -- sh -c 'cd "<repo>" && <command>'
```

   Give your shell tool's call a timeout that covers the command and up to 60 s of waiting for the turn, or run it in the tool's own background mode (never a shell `&`) and wait for it to end; checks that run longer than 30 minutes need `--timeout <seconds>` before the `--`. Exit code 75 with a `herdr-review exclusive: busy` line means it did not run: run the same call again later, never in a shell loop, and never run the command without the wrapper. If the checks fail, do not commit: show the output, name the files you changed (left uncommitted), and stop.
4. Unless the scope is `worktree`, you asked «без коммита» or the user said not to, commit your own changes only. The commit takes its turn in the queue too, since its hooks may build or test (when `BypassSandbox` is available, pass it for `add` as well, since the sandbox keeps `.git` read-only; the checks and the commit are `<runner>` calls and take it anyway, as step 1 says):

```bash
git -C "<repo>" --literal-pathspecs add -- <paths>
<runner> exclusive -- git -C "<repo>" --literal-pathspecs commit -m "<message>" -- <paths>
```

   Inside the double quotes the shell runs a backticked word as a command and expands `$`: escape every backtick, `$`, `"` and `\` in `<message>` with a backslash. List the files in `<paths>` one by one, never a directory or `.`. A decision is committed whole or not at all: when any file it changes already held the user's work, commit none of its files and none of any decision that shares a file with it (repeat until nothing changes); leave them uncommitted and name them. Nothing left to commit → commit nothing. Exit code 75 on the commit means nothing was committed: run the same commit again later, never in a shell loop. If the wrapper itself fails (exit 1 with a `herdr-review exclusive:` line) or git rejects the commit (a hook, a signature), commit nothing: never bypass the wrapper or the hooks, show the output, name the files left staged but uncommitted, and stop. Never push.

5. Report what changed, the check results and the commit hash, or that nothing was committed and why. When a commit was made and anything stayed uncommitted, say that the checks ran on the whole working tree, uncommitted changes included, so they do not vouch for the commit alone.

**Hard rule:** never edit files, revert commits or commit before the user confirms the summary.
