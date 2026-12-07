# Design: `/herdr-review:done` — Post-Review Audit & Tab Cleanup

Date: 2026-12-07
Status: Ready for approval (builder-checked)

## 1. Intent and Why

Code review (`/herdr-review:review`) runs asynchronously in separate herdr tabs: an orchestrator (`rv-<id>: orch`), N reviewers (`rv-<id>: <profile>`), and optionally a fixer (`rv-<id>: fixer`). Even when `settings.close_agents_on_finish: true` is enabled, `run finish` closes only reviewers and the fixer — the orchestrator tab stays open because the orchestrator itself calls `run finish` and prints the final report.

More importantly, the main calling session where the feature was designed and implemented holds the full task context (goals, settled decisions, architecture intent, non-goals, scope boundaries), whereas the orchestrator only saw `--description`, `--plan`, and the reviewers' findings. When a review finishes, the user returns to their main session and repeatedly asks it to inspect what the orchestrator did and close the leftover herdr tabs.

`/herdr-review:done` turns that routine into a single command: the calling session fetches the finished review's artifacts cleanly (without out-of-workspace sandbox prompts), inspects actual git/working-tree changes, critically audits the orchestrator's and fixer's decisions against the current session's context, flags divergences/risks/questions worth revisiting, and closes the review's remaining herdr tabs.

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
1. Provide a new Agent Skill `skills/done/SKILL.md` invoked as `/herdr-review:done` (Claude Code, Antigravity CLI `agy`, Grok), `$herdr-review:done` (Codex), or `done` (OpenCode).
2. Add a read-only CLI subcommand `herdr-review report` that resolves a run like `status`/`close` and returns run metadata, status, `report.md`, `issues.md`, `decisions.md`, fixer reports (`fix-*-report.md`), and (on demand via `--include-reviews`) raw `reviews/*.md` — eliminating out-of-workspace file permission prompts on sandboxed hosts and providing a convenient shell command.
3. Update `prompts/orchestrator.md` so Phase 5 persists each settled or deferred disputed-issue analysis (`### Суть замечания`, `### Анализ`, `### Варианты решения`, `### Рекомендация`, `### Проверка решения`, `### Итог`) to `{RUN_DIR}/decisions.md`, giving the calling session reliable access to *why* disputed decisions were made without scraping terminal scrollback.
4. Gracefully support older runs that predate `decisions.md` (optional pre-close read of the orchestrator via `herdr agent read` if disputed items exist and the orchestrator agent is still open).
5. Close tabs safely and deterministically: only when `phase == "finished"`, always targeting the exact `run_dir` inspected (never `latest`), never passing `--force`.

### Non-Goals
- Covering `delegate` runs (user explicitly chose code review only; `delegate` tabs are intentionally protected against implicit closure and require different plan-verification logic).
- Covering `design-review` inside `/herdr-review:done` (design reviews already execute inside the calling session). `herdr-review report` still accepts `--kind` (defaulting to `None` for exact CLI parity with `status`/`close`, so bare `report` resolves `latest` i.e. `review`, while explicit `<dir>` or `$HERDR_REVIEW_RUN` can inspect any kind unless `--kind` is passed).
- Editing repository files, reverting commits, or committing changes during `/herdr-review:done` — the command is strictly a read-only audit plus tab cleanup; any code changes wait for the user's explicit response.
- Changing `settings.close_agents_on_finish` behavior.
- Bumping plugin version or writing `CHANGELOG.md` (releases are handled separately).

### Anti-Goals
- Parroting `report.md` back without checking actual git commits/working-tree diff or comparing orchestrator decisions against the current session's context.
- Closing tabs of an in-progress (`starting`, `reviewing`, `aggregating`, `fixing`, `disputed`) or `aborted` run.
- Triggering out-of-workspace file reads (`~/.local/state/herdr-review/runs/...`) via host file tools when the CLI can serve the artifacts through the already-approved `<runner>`.
- Unconditionally dumping all raw `reviews/*.md` into the calling session's context when they aren't needed.
- Closing a different run than the one just audited (e.g., if a new review started while reading artifacts).

## 3. Constraints

- **Sandboxed hosts (`agy`, Codex, Claude Code):**
  - Run directories live outside the repo (`~/.local/state/herdr-review/runs/...`). All artifact reads must go through `<runner> report …`.
  - `skills/done/SKILL.md` must follow the exact `test_plugin.py` host contract: `realpath "<skill_dir>/../../bin/herdr-review"` (covering symlinked skill directories) with `command -v herdr-review` fallback; `BypassSandbox: true` guidance for checking/resolving `<runner>` and running `<runner>`/`herdr`; no `$(...)`, backticks, `$HR`, `"<runner>"`, or shell redirections (`<`, `>`) in fenced `bash` blocks; body under `AGY_SKILL_MAX_BYTES` (24,000 bytes).
- **Manifest & plugin validation:**
  - `.antigravity-plugin/plugin.json` `suggestedPrompts` stays at its existing 3 items (`agy` warns on > 3).
  - `tests/unit/test_plugin.py` enforces `EXPECTED_SKILLS`, `agy plugin validate --strict` skill count (4 → 5), and docs/smoke contract assertions.
- **Prompt templates:**
  - `prompts/orchestrator.md` already has `{RUN_DIR}` in its placeholder set; do not introduce unnecessary new placeholders so `EXPECTED["orchestrator.md"]` in `tests/unit/test_prompts.py` remains stable.
- **Security & read safety:**
  - `herdr-review report` must never read secrets or arbitrary files (`runner.log`, `agy/`, `wrappers/`, or symlinks pointing outside `run_dir`).
  - Only whitelisted artifact files inside `run_dir` are read, and only safe non-secret fields from `run.json` are surfaced.
- **Herdr session scoping:**
  - `herdr-review close` enforces same-session checks; `herdr-review report` does not require `HERDR_ENV=1` or a live herdr server (purely read-only on disk).
  - `/herdr-review:done` requires `HERDR_ENV=1` (consistent with every other skill in the plugin, since it interacts with herdr tabs / `close`).

## 4. Approaches Considered

1. **Approach 1 — Skill only (existing `status` + `close` + direct file reads):**
   - *Pros:* Smallest diff; zero Python or prompt changes.
   - *Cons:* Direct reads of `~/.local/state/herdr-review/runs/...` trigger permission prompts or fail under strict host sandboxes (the same limitation `design-review` solved with `run caller`/`run reviews`); requires multiple listing/reading calls; Phase 5 disputed reasoning is missing from disk.
2. **Approach 2 — New read-only CLI `herdr-review report` + new skill:**
   - *Pros:* Solves out-of-workspace sandbox reads in one call; works immediately on already-finished runs; useful directly from a shell.
   - *Cons:* Phase 5 disputed reasoning (`### Анализ`, `### Варианты решения`, `### Проверка решения`) is still only printed to the orchestrator's terminal pane, making post-hoc evaluation fragile if the tab closed or scrollback rolled over.
3. **Approach 3 — Approach 2 + persist Phase 5 disputed analyses to `{RUN_DIR}/decisions.md` (Chosen):**
   - *Pros:* Reliable, structured access to *why* the orchestrator decided each disputed issue (especially under `autodecide`), with zero scrollback fragility and graceful fallback for older runs without `decisions.md`.
   - *Cons:* Small addition to `prompts/orchestrator.md` (one extra file append per disputed issue when `D > 0`).

**User decisions recorded:**
- Approach: **Approach 3**.
- Scope: **Code review (`review`) only** for the skill (no `delegate`).
- Skill name: **`done`** (`/herdr-review:done`, chosen over `accept`).

## 5. Detailed Design

### 5.1 Orchestrator prompt (`prompts/orchestrator.md`) — `{RUN_DIR}/decisions.md`

In `## Phase 5 — disputed issues`:
- Whenever a disputed issue `i/D` is settled — whether by user answer, «не исправлять», «единственный адекватный вариант», or `autodecide` (with `### Проверка решения`) — append its full Russian record to `{RUN_DIR}/decisions.md`:
  ```markdown
  ## [Спорное i/D] <title>
  ### Суть замечания
  …
  ### Анализ
  …
  ### Варианты решения
  **Вариант A: …** Плюсы: … Минусы: …
  **Вариант B: …** Плюсы: … Минусы: …
  ### Рекомендация
  Вариант X, потому что …
  ### Проверка решения
  … (only when decided in autodecide mode)
  ### Итог
  Решение: <пользователь / autodecide / единственный адекватный вариант> — <выбранный вариант / «не исправлять»>.
  Пометка «под вопросом»: <причина> (only if marked «под вопросом»)
  Правка: <hash коммита / применено, не закоммичено: причина / не применено: причина / без правки>.
  ```
- When the user answers «стоп», append the current and every remaining disputed issue to `{RUN_DIR}/decisions.md` with their `### Суть замечания` / `### Анализ` / `### Варианты решения` / `### Рекомендация` (for the current issue; for remaining deferred issues, title + recommendation) and `### Итог`: `отложено по «стоп» (рекомендация: Вариант X)`.
- When `D = 0`, `{RUN_DIR}/decisions.md` is not created.
- Add a Red Flags row reminding the orchestrator not to skip `{RUN_DIR}/decisions.md` in Phase 5.

*(Design call: write each issue to `decisions.md` as it finishes its apply/record step in Phase 5 — rather than once in Phase 6 — so if a run is interrupted mid-Phase 5 or hits a fixer failure, earlier decisions are already preserved.)*

### 5.2 Read-only CLI subcommand: `herdr-review report`

Add a top-level parser subcommand in `herdr_review/cli.py`, backed by a dedicated module `herdr_review/report.py`:

```
herdr-review report [DIR] [--run DIR] [--kind {review,design-review,delegate}] [--include-reviews] [--json]
```

#### Resolution & Side Effects
- Reuses `status_run_spec(args)` and `resolve_status_run_dir(..., kind=args.kind)` verbatim with `--kind` defaulting to `None` (exact parity with `status` and `close` in `herdr_review/cli.py:111,117`: bare `report` resolves `latest` i.e. `review`; explicit `DIR`/`--run` or `HERDR_REVIEW_RUN` inspects that run regardless of kind unless `--kind` is explicitly passed; `--kind review` restricts resolution to code review runs; legacy basename slug fallback applies for `review`).
- Purely read-only: never invokes `herdr`, never checks `HERDR_ENV`, never mutates `status.json` or `runner.log`.

#### Safe Artifact Loading (`herdr_review/report.py`)
- `RunStatus.load(run_dir)` is required (missing or corrupt `status.json` raises `RunnerError`, exit 1).
- `_read_run_json(run_dir)` is optional (missing/unreadable falls back to `run_kind = "review"` and `None` for run.json-only fields, matching `cmd_status`).
- Safe file helper `_read_run_file(run_root: Path, path: Path) -> str | None`:
  - Returns `None` if `path` does not exist.
  - Refuses symlinks pointing outside `run_root` (if `path.is_symlink()` and resolved target is not strictly inside `run_root`, treat as absent / skip rather than leaking arbitrary host files) and refuses non-regular files (directories, FIFOs, sockets).
  - Reads UTF-8 with `errors="replace"`; raises `RunnerError` on unexpected read `OSError`.
- Artifacts read:
  - `report.md` → `report: str | None`
  - `issues.md` → `issues: str | None`
  - `decisions.md` → `decisions: str | None`
  - Fixer reports (`fix_reports: list[dict]`): scan top-level entries of `run_dir` matching `^fix-(auto|\d+)-report\.md$`. Sort naturally: `"auto"` first (key `(0, 0)`), then numeric ascending `(1, int(num))` so `fix-2-report.md` precedes `fix-10-report.md`. Each item: `{"id": "auto" | "<N>", "name": "<filename>", "content": "<str>"}`.
  - Raw reviews (`reviews/*.md`):
    - Order: profiles listed in `run.json["reviewers"]` (preserving order, deduplicated), followed by any additional `*.md` stems in `<run_dir>/reviews/` sorted lexicographically.
    - Only regular files safely inside `run_root` are included.
    - `available_reviews: list[str]` — always present in `--json`, listing those profile names in order.
    - `reviews: dict[str, {"path": str, "content": str}]` — **present only when `--include-reviews` is passed** (omitted otherwise, so absence of the key distinguishes "not requested" from "requested and empty `{}`").

*(Design call: exclude `fix-*.md` task templates from the bundle. `issues.md` + `decisions.md` + `fix-*-report.md` + git diffs carry the complete signal without duplicating ~2.5 KB of fixer prompt boilerplate per task.)*

#### `--json` Output Schema
A single JSON object printed to stdout:
- All fields from a copy of `status.json` (`run_id`, `phase`, `repo`, `branch`, `base`, `merge_base`, `autodecide`, `autodecide_switched_at`, `waiting_for_user`, `drift`, `drift_status`, `commits`, `abort_reason`, `started_at`, `updated_at`, `finished_at`, `closed_at`, `orchestrator`, `agents`, etc.).
- Augmented/normalized metadata:
  - `run_dir`: `str(run_dir)`
  - `run_kind`: resolved kind string (`"review"`, `"design-review"`, `"delegate"`)
  - `scope`: from `run.json` (`str | None`)
  - `head`: from `run.json` (`str | None`, launch `START_HEAD`)
  - `merge_base`: `status.json` value, falling back to `run.json` (`str | None`)
  - `description`: from `run.json` (`str | None`)
  - `plan`: from `run.json` (`str | None`)
  - `uncommitted`: from `run.json` (`list[str] | None`)
  - `close_agents_on_finish`: from `run.json` (`bool | None`)
- Artifacts:
  - `report`: `str | None`
  - `issues`: `str | None`
  - `decisions`: `str | None`
  - `fix_reports`: `list[{"id": str, "name": str, "content": str}]`
  - `available_reviews`: `list[str]`
  - `reviews` *(only when `--include-reviews` is set)*: `dict[str, {"path": str, "content": str}]`

*(Design call: never expose `run.json` fields that carry session/socket internals or profile args/env — e.g. `herdr_socket_path`, `herdr_session`, `reviewers[*].args`, `env_keys`. Keeping `report --json` clean avoids accidental leaks while staying aligned with `status --json`.)*

#### Plain-Text Output (without `--json`)
- If `report` is present and has non-whitespace content: print `report` verbatim (with trailing newline).
- Otherwise: print concise Russian fallback lines:
  ```
  run <run_id>  phase: <phase> — report.md ещё не создан
  dir: <run_dir>
  ```
  (including `abort_reason: <reason>` when present).
- If `--include-reviews` is also passed without `--json`: append each available review under a clear header `\n--- review: <profile> ---\n<content>`.
- Exit code `0` on success (including when `report.md` does not exist yet); exit code `1` on errors (no runs, invalid `--kind`, corrupt/missing `status.json`, unreadable file).

### 5.3 New Skill: `skills/done/SKILL.md` (`/herdr-review:done`)

#### Frontmatter
- `name: done`
- `description`: Trigger when the user invokes `/herdr-review:done`, says «ревью закончилось», «проверь итоги ревью», «посмотри что сделал оркестратор и закрой вкладки», or wants to audit a finished herdr-review code review against the current session's context and close its herdr tabs. Requires `HERDR_ENV=1`.

#### Execution Steps
1. **Preconditions:**
   - Verify `test "${HERDR_ENV:-}" = 1 && echo inside-herdr` (if empty → «сессия не внутри herdr — запустите её в панели herdr» and stop).
   - Resolve `<runner>` via standalone `realpath "<skill_dir>/../../bin/herdr-review"` (fallback `command -v herdr-review`). Full Antigravity `BypassSandbox: true` and unquoted-`<runner>` / no-shell-wrapper rules matching `skills/auto-decide/SKILL.md`.
2. **Parse optional arguments:**
   - Optional explicit run directory path → pass `--run "<dir>"` to `report`.
   - Optional `no-close` / `keep-open` (or Russian «не закрывай вкладки») → skip Step 6 (`close`).
   - Any remaining free text → extra focus / question from the user to emphasize in the audit.
3. **Fetch the run bundle:**
   ```bash
   <runner> report --kind review --json
   ```
   (or with `--run "<dir>"` when an explicit run directory was given).
   - Exit 1 → show stderr verbatim and stop («no runs of kind review for this workspace» usually means wrong checkout).
4. **Phase gate (safety before inspection/close):**
   - Extract `run_dir`, `run_id`, `phase`, `waiting_for_user`, `abort_reason`, `agents`, `orchestrator`.
   - If `phase` is in progress (`starting`, `reviewing`, `aggregating`, `fixing`, `disputed`): **do NOT call `close`**. Report `run_id`, `phase`, agent states, and whether `waiting_for_user` is true (pointing to `rv-<run_id>: orch`), then stop.
   - If `phase == "aborted"`: **do NOT call `close`**. Show `abort_reason` (and `report` if present), tell the user tabs were left open for inspection, print `<runner> close --run <run_dir>`, and stop.
   - Only when `phase == "finished"` → continue.
5. **Audit artifacts and actual repository state (strictly read-only):**
   - Review `report`, `issues`, `decisions`, `fix_reports`, `agents`, `drift`/`drift_status`, `autodecide`/`autodecide_switched_at`, `scope`, `commits`, `uncommitted`.
   - **Verify actual git changes** (read-only git commands only — never edit, stage, commit, checkout, stash, or reset):
     - If `commits` is non-empty: check whether `branch` matches current branch and `head` is an ancestor of `HEAD`; inspect actual diffs (`git show --stat` and `git show <hash>` for each commit in `commits`, or `git diff <head>..HEAD` when clean linear range) to verify what the fixer actually changed vs. what `report`/`issues`/`decisions` claim.
     - If `scope == "worktree"`, OR `report`/`fix_reports` mention `applied, not committed` / «применено, не закоммичено», OR `drift` is true: run `git status --short` and `git diff` to inspect uncommitted fixes in the working tree.
     - Verify whether any path listed in `uncommitted` (pre-review user work) was unexpectedly altered or committed.
   - **Selective raw reviews (only when warranted):**
     - If any `DISMISSED` item looks suspicious against this session's context, or an entry in `issues`/`decisions` looks ambiguous or incomplete, or `report` is missing, load raw reviews:
       ```bash
       <runner> report --kind review --include-reviews --run "<run_dir>" --json
       ```
     - Otherwise skip loading raw reviews to keep context lean.
   - **Legacy fallback for older runs without `decisions.md`:**
     - If `decisions` is `null`, there were disputed items (in `issues` or `report`), `orchestrator.name` is set, and `closed_at` is `null`: **before closing tabs**, read the orchestrator's scrollback once by its run-unique agent name:
       ```bash
       herdr agent read "<orchestrator.name>" --source recent-unwrapped --lines 200
       ```
     - *(Design call: use `herdr agent read "<orchestrator.name>"` instead of `herdr pane read "<orchestrator.pane>"`. Agent names like `hrxxxx-orch` are unique per run, whereas pane IDs like `w1:p2` are server-local and can be reissued after a herdr restart or match another session — so `agent read` fails closed with `agent_not_found` instead of reading an unrelated terminal pane.)*
     - If the agent is already gone or unreadable, continue gracefully without failing.
6. **Close the finished run's tabs:**
   - Unless `no-close` / `keep-open` was requested:
     ```bash
     <runner> close --run "<run_dir>"
     ```
   - Always pass the exact `run_dir` from Step 3 (never `latest`) and never pass `--force`.
   - If `close` fails (e.g., called from a different herdr session) or reports `left_open`, keep going and surface that clearly in the final response.
7. **Deliver the critical audit in Russian:**
   - Compare every notable orchestrator/fixer action against **this session's context** (requirements, architectural choices, non-goals, user preferences discussed in this session) AND against the real diff:
     1. **Итог и вкладки:** `run_id`, ветка, объём (`commits` / `worktree`), количество коммитов и/или незакоммиченных правок, результат закрытия вкладок (`closed`, `already_closed`, `left_open`, `exclusive_stopped`, или предупреждение при ошибке `close`).
     2. **Оценка действий оркестратора и фиксера:**
        - Коротко: что сделано по делу (без дословного переписывания таблицы `report.md`).
        - **Расхождения с контекстом этой сессии и сомнительные решения:** где оркестратор (особенно в `autodecide` или в `AUTO`) принял решение, идущее вразрез с тем, что здесь задумывалось/договаривалось, сменил контракт/границы задачи, сделал лишний рефакторинг или неполный фикс; где `DISMISSED` выглядит сомнительно и ревьюер мог быть прав.
        - **Хвосты и предупреждения:** пункты «под вопросом», отложенные по «стоп», `skipped` или «применено, не закоммичено», упавшие ревьюеры (`failed`/`gone`), `drift`, `exclusive_stopped`.
     3. **Вопросы пользователю (если есть):** конкретные, сфокусированные вопросы по каждому пункту, который стоит подтвердить, откатить или переделать — с короткой рекомендацией. Если всё чисто и полностью согласуется с контекстом сессии, сказать об этом прямо.
   - **Hard rule:** Never edit files, revert commits, or make commits during `/herdr-review:done` — wait for the user's decision.

### 5.4 Cross-References, Docs, and Tests

- `skills/review/SKILL.md` (`## 7. Later`): mention `/herdr-review:done` for reviewing what the orchestrator did and closing finished review tabs (keeping `status` and `close` notes intact).
- `README.md`:
  - Update skill count ("five Agent Skills") and list `done` in intro, Grok, Antigravity CLI, Codex, and OpenCode install sections.
  - Add `### done — audit a finished review and close its tabs` under `## Usage`.
  - Document `herdr-review report` (with `--include-reviews`, `--json`, `--kind`) under `### The CLI`.
  - Add `decisions.md` to the run-directory artifact list in `### During the run` → **The end**.
- `tests/SMOKE.md`: add item 20 exercising `/herdr-review:done`, `herdr-review report`, `decisions.md`, and the in-progress/aborted non-closing guards.
- Automated tests:
  - `tests/unit/test_report.py` (or in `test_cli.py` + `test_report.py`): artifact loading, natural sorting of `fix-auto-report.md` / `fix-2-report.md` / `fix-10-report.md`, `--include-reviews` inclusion/omission, review ordering, symlink escape rejection, non-regular file skipping, missing `report.md` fallback, corrupt/missing `status.json` error, `--kind` validation, non-secret `run.json` filtering, plain-text vs `--json` output, and no `HERDR_ENV` requirement.
  - `tests/unit/test_prompts.py`: assert `orchestrator.md` instructs saving Phase 5 disputed analyses/decisions (including «стоп» deferrals and Red Flags entry) to `{RUN_DIR}/decisions.md`, while preserving the placeholder set.
  - `tests/unit/test_plugin.py`: add `"done"` to `EXPECTED_SKILLS`, update `AgyValidateTest` skill count to 5, add `test_done_skill_contract` (verifying `report --kind review --json`, `--include-reviews`, `close --run`, `herdr agent read`, read-only/non-closing phase guards, and `agy`/sandbox bash-block hygiene), and extend `DocsAgyContractTest` for `/herdr-review:done` and `herdr-review report`.
  - `tests/bats/status.bats` (or `tests/bats/report.bats`): end-to-end CLI smoke for `herdr-review report` (text + `--json` + `--include-reviews` + missing run error).

## 6. What Is Left to the Builder

- Internal helper decomposition inside `herdr_review/report.py` and wiring into `herdr_review/cli.py`.
- Exact Russian wording of `skills/done/SKILL.md` and `prompts/orchestrator.md` additions within the required headings, flags, and safety rules above.
- Whether `tests/bats` tests for `report` live in `tests/bats/status.bats` or a new `tests/bats/report.bats`.
- Exact unit-test class/method layout across `tests/unit/test_report.py`, `tests/unit/test_cli.py`, `tests/unit/test_prompts.py`, and `tests/unit/test_plugin.py`.
