# Design: `/herdr-review:done` — Post-Review Audit & Tab Cleanup

Date: 2026-12-07
Status: Ready for approval (builder-checked & design-reviewed)

## 1. Intent and Why

Code review (`/herdr-review:review`) runs asynchronously in separate herdr tabs: an orchestrator (`rv-<id>: orch`), N reviewers (`rv-<id>: <profile>`), and optionally a fixer (`rv-<id>: fixer`). Even when `settings.close_agents_on_finish: true` is enabled, `run finish` closes only reviewers and the fixer — the orchestrator tab stays open because the orchestrator itself calls `run finish` and prints the final report.

More importantly, the main calling session where the feature was designed and implemented holds the full task context (goals, settled decisions, architecture intent, non-goals, scope boundaries), whereas the orchestrator only saw `--description`, `--plan`, and the reviewers' findings. When a review finishes, the user returns to their main session and repeatedly asks it to inspect what the orchestrator did and close the leftover herdr tabs.

`/herdr-review:done` turns that routine into a single command: the calling session fetches the finished review's artifacts cleanly in bounded chunks (without out-of-workspace sandbox prompts or host stdout truncation), inspects actual git/working-tree changes, critically audits the orchestrator's and fixer's decisions against the current session's context, flags divergences/risks/questions worth revisiting, and closes the review's remaining herdr tabs.

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
1. Provide a new Agent Skill `skills/done/SKILL.md` invoked as `/herdr-review:done` (Claude Code, Antigravity CLI `agy`, Grok), `$herdr-review:done` (Codex), or `done` (OpenCode).
2. Add a read-only CLI subcommand `herdr-review report` that resolves a run like `status`/`close`:
   - `--json` returns compact run metadata + an `artifacts` index (byte/line sizes, reviewer collection states, `decisions_expected`, `uncommitted_paths`) that stays well below every host's stdout limit;
   - individual artifacts (`report.md`, `issues.md`, `decisions.md`, staged `plan`, fixer reports `fix-*-report.md`, compact fixer task headers `fix-*.md`, and single-profile `reviews/<profile>.md`) are fetched selectively via `--artifact` or repeatable `--review <profile>` — eliminating out-of-workspace file permission prompts on sandboxed hosts and providing a convenient shell command.
3. Update `prompts/orchestrator.md` so Phase 5 persists each disputed-issue analysis and outcome (`## [Спорное i/D] #N <title>`, reasoning, «Проверка решения», `### Итог` linking to `fix-<n>-report.md`) to `{RUN_DIR}/decisions.md`, including write-before-wait durability and failure/skip stubs — giving the calling session reliable access to *why* disputed decisions were made without scraping terminal scrollback.
4. Gracefully support older runs that predate `decisions.md` by exposing `decisions_expected` (from `<run_dir>/orchestrator.md`) and compact `fix_tasks` headers (the `Issue:`/`Location:`/`Problem:`/`Decision:` and `## Fixes to apply` prefix before `## Files changed during the review`) — with no fragile terminal scrollback scraping and no direct `herdr` dependency in the skill.
5. Close tabs safely and deterministically: only when `phase == "finished"`, always targeting the exact resolved `run_dir` inspected (never `latest`), skipping `close` when `closed_at` is already set, and never passing `--force`.

### Non-Goals
- Covering `delegate` runs (user explicitly chose code review only; `delegate` tabs are intentionally protected against implicit closure and require different plan-verification logic).
- Covering `design-review` inside `/herdr-review:done` (design reviews already execute inside the calling session). `herdr-review report` still accepts `--kind` (defaulting to `None` for exact CLI parity with `status`/`close`, so bare `report` resolves `latest` i.e. `review`, while explicit `<dir>` or `$HERDR_REVIEW_RUN` can inspect any kind unless `--kind` is passed).
- Editing repository files, reverting commits, or committing changes during `/herdr-review:done` — the command is strictly a read-only audit plus tab cleanup; any code changes wait for the user's explicit response.
- Changing `settings.close_agents_on_finish` behavior.
- Bumping plugin version or writing `CHANGELOG.md` (releases are handled separately).

### Anti-Goals
- Parroting `report.md` back without checking actual git commits/working-tree diff or comparing orchestrator decisions against the current session's context.
- Dumping all artifacts in one giant JSON blob that exceeds host output limits (Claude Code ~30 KB spill, Codex middle-truncation, `agy` truncation) and silently drops `issues`/`decisions`.
- Closing tabs of an in-progress (`starting`, `reviewing`, `aggregating`, `fixing`, `disputed`) or `aborted` run.
- Triggering out-of-workspace file reads (`~/.local/state/herdr-review/runs/...`) via host file tools when the CLI can serve the artifacts through the already-approved `<runner>`.
- Unconditionally loading all raw `reviews/*.md` into the calling session's context when only one specific reviewer (or none) is needed.
- Misattributing post-run user commits or mixed `worktree` edits to the fixer.
- Closing a different run than the one just audited (e.g., if a new review started while reading artifacts).

## 3. Constraints

- **Sandboxed hosts (`agy`, Codex, Claude Code):**
  - Run directories live outside the repo (`~/.local/state/herdr-review/runs/...`). All artifact reads (including staged `<run_dir>/plan/`) must go through `<runner> report …`.
  - `skills/done/SKILL.md` must follow the exact `test_plugin.py` host contract: `realpath "<skill_dir>/../../bin/herdr-review"` (covering symlinked skill directories) with `command -v herdr-review` fallback; `BypassSandbox: true` guidance for checking/resolving `<runner>` and running `<runner>`; no `$(...)`, backticks, `$HR`, `"<runner>"`, or shell redirections (`<`, `>`) in fenced `bash` blocks; body under `AGY_SKILL_MAX_BYTES` (24,000 bytes).
- **Manifest & plugin validation:**
  - `.antigravity-plugin/plugin.json` `suggestedPrompts` stays at its existing 3 items (`agy` warns on > 3).
  - `tests/unit/test_plugin.py` enforces `EXPECTED_SKILLS`, `agy plugin validate --strict` skill count (4 → 5), and docs/smoke contract assertions.
- **Prompt templates:**
  - `prompts/orchestrator.md` already has `{RUN_DIR}` in its placeholder set; do not introduce unnecessary new placeholders so `EXPECTED["orchestrator.md"]` in `tests/unit/test_prompts.py` remains stable.
- **Security & read safety:**
  - `herdr-review report` must never read secrets or arbitrary files (`runner.log`, `agy/`, `wrappers/`, or any symlink — whether on a directory like `reviews/` or `plan/` or on a file).
  - Open whitelisted artifacts with `O_NOFOLLOW`, verify `S_ISREG` via `fstat`, verify every path component stays inside resolved `run_root`, and cap each artifact read at 1 MiB (`MAX_ARTIFACT_BYTES = 1_048_576`) with an explicit truncation indicator.
  - Surface only safe non-secret fields from `run.json`.
- **Herdr session scoping:**
  - `herdr-review close` enforces same-session checks; `herdr-review report` does not require `HERDR_ENV=1` or a live herdr server (purely read-only on disk).
  - `/herdr-review:done` requires `HERDR_ENV=1` (consistent with every other skill in the plugin, since it closes herdr tabs via `<runner> close`).

## 4. Approaches Considered

1. **Approach 1 — Skill only (existing `status` + `close` + direct file reads):**
   - *Pros:* Smallest diff; zero Python or prompt changes.
   - *Cons:* Direct reads of `~/.local/state/herdr-review/runs/...` trigger permission prompts or fail under strict host sandboxes (the same limitation `design-review` solved with `run caller`/`run reviews`); requires multiple listing/reading calls; Phase 5 disputed reasoning is missing from disk.
2. **Approach 2 — New read-only CLI `herdr-review report` + new skill:**
   - *Pros:* Solves out-of-workspace sandbox reads cleanly; works immediately on already-finished runs; useful directly from a shell.
   - *Cons:* Phase 5 disputed reasoning (`### Анализ`, `### Варианты решения`, `### Проверка решения`) is still only printed to the orchestrator's terminal pane, making post-hoc evaluation fragile if the tab closed or scrollback rolled over.
3. **Approach 3 — Approach 2 + persist Phase 5 disputed analyses to `{RUN_DIR}/decisions.md` (Chosen):**
   - *Pros:* Reliable, structured access to *why* the orchestrator decided each disputed issue (especially under `autodecide`), with zero scrollback fragility and graceful fallback via compact `fix_tasks` headers for older runs without `decisions.md`.
   - *Cons:* Small addition to `prompts/orchestrator.md` (append per disputed issue when `D > 0`).

**User decisions recorded:**
- Approach: **Approach 3**.
- Scope: **Code review (`review`) only** for the skill (no `delegate`).
- Skill name: **`done`** (`/herdr-review:done`, chosen over `accept`).

## 5. Detailed Design

### 5.1 Orchestrator prompt (`prompts/orchestrator.md`) — `{RUN_DIR}/decisions.md`

In `## Phase 5 — disputed issues`:
- **Write-before-wait durability & append semantics:**
  - Always **append to the end** of `{RUN_DIR}/decisions.md` preserving all previous entries (explicitly instruct the orchestrator never to overwrite earlier sections when using file-write tools).
  - As soon as the orchestrator presents the analysis for disputed issue `i/D` (`#N` = issue number from `issues.md`) — **before** calling `run notify` / ending its turn in interactive mode, and **before** applying the decision in `autodecide` mode — append the analysis block to `{RUN_DIR}/decisions.md`:
    ```markdown
    ## [Спорное i/D] #N <title>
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
    ```
  - Once that issue is settled (and applied if not «не исправлять»), immediately append its `### Итог` block directly beneath it (since disputed issues are handled strictly one at a time, `### Итог` always lands under its own section):
    ```markdown
    ### Итог
    Решение: <пользователь / autodecide / единственный адекватный вариант> — <выбранный вариант / «не исправлять»>.
    Пометка «под вопросом»: <причина> (only if marked «под вопросом»)
    Правка: <fix-<n>-report.md — hash коммита | fix-<n>-report.md — применено, не закоммичено: причина | fix-<n>-report.md — не применено: причина | без правки>.
    ```
  - Including `#N` (row number in `issues.md`) and the exact fixer report filename (`fix-<n>-report.md`, or `без правки`) establishes a deterministic link across `issues.md` ↔ `decisions.md` ↔ `fix-<n>-report.md`, even in `worktree` scope (no commit hash) or when `fix-<n>` numbering differs between issue index and disputed index.
- **Stop & failure/skip paths:**
  - On «стоп»: append `### Итог` to the current issue (`Решение: отложено по «стоп» (рекомендация: Вариант X). Правка: без правки.`) and append an entry `## [Спорное j/D] #N <title>` with `### Итог: отложено по «стоп» (рекомендация: Вариант X)` for every remaining disputed issue.
  - On fixer failure in Phase 4 (when Phase 5 is skipped while `D > 0`) or fixer failure mid-Phase 5: append a stub entry `## [Спорное j/D] #N <title>` with `### Итог: не разобрано — <причина>` for each remaining unsettled disputed issue so `{RUN_DIR}/decisions.md` clearly distinguishes failure-skipped runs from legacy runs.
- When `D = 0`, `{RUN_DIR}/decisions.md` is not created.
- Add a Red Flags row reminding the orchestrator not to skip `{RUN_DIR}/decisions.md` in Phase 5 (and to append rather than overwrite).

### 5.2 Read-only CLI subcommand: `herdr-review report`

Add a top-level parser subcommand in `herdr_review/cli.py`, backed by a dedicated module `herdr_review/report.py` (no circular import: `cmd_report` resolves `run_dir`, loads `RunStatus` and `run_json` via `cli.py`'s helpers, and passes them into `herdr_review/report.py`):

```
herdr-review report [DIR] [--run DIR] [--kind {review,design-review,delegate}] [--artifact NAME | --review PROFILE ...] [--json]
```

`--artifact` and `--review` are mutually exclusive; `--review` is repeatable (`action="append"`).

#### Resolution & Side Effects
- Reuses `status_run_spec(args)` and `resolve_status_run_dir(..., kind=args.kind)` verbatim with `--kind` defaulting to `None` (exact parity with `status` and `close` in `herdr_review/cli.py:111,117`: bare `report` resolves `latest` i.e. `review`; explicit `DIR`/`--run` or `HERDR_REVIEW_RUN` inspects that run regardless of kind unless `--kind` is explicitly passed; `--kind review` restricts resolution to code review runs; legacy basename slug fallback applies for `review`).
- Purely read-only: never invokes `herdr`, never checks `HERDR_ENV`, never mutates `status.json` or `runner.log`.

#### Safe Artifact Loading (`herdr_review/report.py`)
- `RunStatus.load(run_dir)` is required (missing or corrupt `status.json` raises `RunnerError`, exit 1).
- `run_json` is optional (missing/unreadable falls back to `run_kind = "review"` and `None` for run.json-only fields, matching `cmd_status`).
- `run_root = Path(run_dir).resolve()`; `run_dir` in all outputs is `str(run_root)`.
- Hardened file reader (`_read_run_file(run_root: Path, *parts: str) -> tuple[str, bool] | None`):
  - Validates every relative path component (no empty parts, no `/`, `\`, `.`, `..`).
  - Rejects symlinks at **every** component under `run_root` (including subdirectories `reviews/` and `plan/` as well as leaf files) — genuine run artifacts are never symlinks.
  - Verifies `candidate.resolve(strict=True).is_relative_to(run_root)`.
  - Opens with `os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC`, checks `stat.S_ISREG(os.fstat(fd).st_mode)`, and reads at most `MAX_ARTIFACT_BYTES + 1` (`1_048_576 + 1`) bytes; if larger, decodes the first `MAX_ARTIFACT_BYTES` bytes cleanly (`errors="replace"`) and marks `truncated = True`.
  - Missing file or rejected symlink/non-regular file returns `None`; unexpected `OSError` raises `RunnerError`.
- Artifacts discovered under `run_root`:
  - `report.md` → artifact name `report`
  - `issues.md` → artifact name `issues`
  - `decisions.md` → artifact name `decisions`
  - Staged plan copy inside `plan/` → artifact name `plan` (if `plan/` is a real directory inside `run_root` containing a safe regular file created by `launch.py:plan_reference`; when `run_json["plan"]` names a file inside `plan/`, match that basename first, else the sole/first sorted regular file in `plan/`).
  - Fixer reports (`fix_reports`): top-level files matching `^fix-(auto|\d+)-report\.md$`, sorted naturally (`"auto"` first via `(0, 0)`, then numeric ascending `(1, int(num))`). Selectable as `fix-reports` (all combined) or `fix-report:<id>`.
  - Fixer task headers (`fix_tasks`): top-level files matching `^fix-(auto|\d+)\.md$`, sorted naturally. For each file, extract its **compact header** — all text preceding the first line matching `^## Files changed during the review\s*$` (trimmed of trailing blank lines; full file if the heading is absent, subject to the 1 MiB cap). This captures `## Fixes to apply` (AUTO) and `Issue:`/`Location:`/`Problem:`/`Decision:` (disputed decisions) in a few hundred bytes without the 9–19 KB of repeated fixer-prompt boilerplate. Selectable as `fix-tasks` (all headers combined) or `fix-task:<id>`.
  - Reviewer files (`reviews/*.md`): ordered by profiles listed in `run.json["reviewers"]` (preserving order, deduplicated), followed by any additional `*.md` stems in `reviews/` sorted lexicographically. Joined with `status.json["agents"]` (role `"reviewer"`) so each index entry reports `{profile, name, state, result_ok, collected, bytes, lines}` — distinguishing valid `collected` reviews from partial/failed files. Selectable individually via repeatable `--review <profile>`.
  - `decisions_expected`: `bool` computed by safely reading `orchestrator.md` inside `run_root` and checking whether `"decisions.md"` appears in it (`False` if missing). Accurately distinguishes legacy runs (predating `decisions.md`) from new runs where Phase 5 had `D = 0` or was skipped, without relying on `__version__`.

#### Output Modes

1. **Default `--json` (no `--artifact`, no `--review`) — compact metadata + artifact index (~2–4 KB, never truncated):**
   - All fields from a copy of `status.json` (`run_id`, `phase`, `repo`, `branch`, `base`, `merge_base`, `autodecide`, `autodecide_switched_at`, `waiting_for_user`, `drift`, `drift_status`, `commits`, `abort_reason`, `started_at`, `updated_at`, `finished_at`, `closed_at`, `orchestrator`, `agents`, etc.).
   - Augmented/normalized safe metadata:
     - `run_dir`: `str(run_root)`
     - `run_kind`: resolved kind string (`"review"`, `"design-review"`, `"delegate"`)
     - `scope`: from `run.json` (`str | None`)
     - `head`: from `run.json` (`str | None`, launch `START_HEAD`)
     - `merge_base`: `status.json` value, falling back to `run.json` (`str | None`)
     - `description`: from `run.json` (`str | None`)
     - `plan`: from `run.json` (`str | None`)
     - `uncommitted`: from `run.json` (`list[str] | None`)
     - `uncommitted_paths`: deduplicated list of paths extracted from `uncommitted` via `gitutil.status_paths` (`list[str]`, empty list if `uncommitted` is absent/empty)
     - `close_agents_on_finish`: from `run.json` (`bool | None`)
     - `decisions_expected`: `bool`
   - `artifacts` index object:
     - `report`: `{"name": "report.md", "bytes": int, "lines": int} | None`
     - `issues`: `{"name": "issues.md", "bytes": int, "lines": int} | None`
     - `decisions`: `{"name": "decisions.md", "bytes": int, "lines": int} | None`
     - `plan`: `{"name": "<filename>", "bytes": int, "lines": int} | None`
     - `fix_reports`: `list[{"id": str, "name": str, "bytes": int, "lines": int}]`
     - `fix_tasks`: `list[{"id": str, "name": str, "bytes": int, "lines": int}]` *(byte/line counts of the extracted compact header)*
     - `reviews`: `list[{"profile": str, "name": str, "state": str | None, "result_ok": bool, "collected": bool, "bytes": int, "lines": int}]`

   *(Design call: returning compact metadata + index from `--json` rather than an inline bundle avoids hitting host stdout truncation limits — real runs in this repo already reach 27–50 KB without `decisions.md` and 47–96 KB with reviews — while each individual `--artifact` / `--review` read stays small and clean in plain text. Never expose `run.json` internals such as `herdr_socket_path`, `herdr_session`, `reviewers[*].args`, or `env_keys`.)*

2. **Default plain text (no `--artifact`, no `--review`, no `--json`):**
   - If `report.md` exists and has non-whitespace content: print `report.md` verbatim (with trailing newline; if truncated at 1 MiB, append `[truncated at 1048576 bytes]`).
   - Otherwise: print concise Russian fallback lines and exit `0`:
     ```
     run <run_id>  phase: <phase> — report.md ещё не создан
     dir: <run_dir>
     ```
     (including `abort_reason: <reason>` when present).

3. **`--artifact <NAME>` (plain text or `--json`):**
   - Supported values: `report`, `issues`, `decisions`, `plan`, `fix-reports`, `fix-report:<id>`, `fix-tasks`, `fix-task:<id>`. Unknown artifact selector or missing target artifact → exit `1` with clear stderr message.
   - Plain text: prints content verbatim (for `fix-reports` / `fix-tasks`, prints each item under a `--- <name> ---` separator; if none exist, exits `1`).
   - With `--json`: for single artifacts returns `{"run_dir": str, "artifact": str, "name": str, "content": str, "truncated": bool}`; for `fix-reports` / `fix-tasks` returns `{"run_dir": str, "artifact": str, "items": [{"id": str, "name": str, "content": str, "truncated": bool}, ...]}`.

4. **`--review <PROFILE>` (repeatable; plain text or `--json`):**
   - Validates each profile name (safe single component, no separators/`..`) and loads `reviews/<profile>.md`. Missing profile → exit `1` with clear stderr message naming the missing profile and available profiles.
   - Plain text: single profile prints content verbatim; multiple profiles print each under `--- review: <profile> ---`.
   - With `--json`: returns `{"run_dir": str, "reviews": {<profile>: {"path": str, "state": str | None, "result_ok": bool, "collected": bool, "content": str, "truncated": bool}}}` (aligned with `run reviews`).

#### Exit Codes
- `0` on success (including default plain-text fallback when `report.md` does not exist yet).
- `1` on runtime errors (no run found, kind mismatch with an explicit run dir, corrupt/missing `status.json`, unknown/missing `--artifact` or `--review`, unreadable file).
- `2` on CLI argument parse errors (including invalid `--kind` value or mutually exclusive `--artifact` + `--review`, matching `argparse` parity with `status`/`close`).

### 5.3 New Skill: `skills/done/SKILL.md` (`/herdr-review:done`)

#### Frontmatter
- `name: done`
- `description`: Trigger when the user invokes `/herdr-review:done`, says «ревью закончилось», «проверь итоги ревью и закрой вкладки», or «посмотри что сделал оркестратор» — audits a finished herdr-review code review against the current session's context and closes its herdr tabs. Explicitly note that a plain request to **only** close tabs without auditing results (e.g. «Закрой вкладки ревью») should use `herdr-review close` (see `review` skill), not this skill. Requires `HERDR_ENV=1`.

#### Execution Steps
1. **Preconditions:**
   - Verify `test "${HERDR_ENV:-}" = 1 && echo inside-herdr` (if empty → «сессия не внутри herdr — запустите её в панели herdr» and stop).
   - Resolve `<runner>` via standalone `realpath "<skill_dir>/../../bin/herdr-review"` (fallback `command -v herdr-review`). Full Antigravity `BypassSandbox: true` and unquoted-`<runner>` / no-shell-wrapper rules matching `skills/auto-decide/SKILL.md`.
2. **Parse optional arguments:**
   - Optional explicit run directory path → pass `--run "<dir>"` to `report`.
   - Optional `no-close` / `keep-open` (or Russian «не закрывай вкладки») → skip Step 6 (`close`).
   - Any remaining free text → extra focus / question from the user to emphasize in the audit.
3. **Fetch compact run metadata & artifact index:**
   ```bash
   <runner> report --kind review --json
   ```
   (or with `--run "<dir>"` when an explicit run directory was given).
   - Exit 1 → show stderr verbatim and stop («no runs of kind review for this workspace» usually means wrong checkout).
4. **Phase gate (safety before inspection/close):**
   - Extract `run_dir`, `run_id`, `repo`, `phase`, `scope`, `branch`, `head`, `merge_base`, `waiting_for_user`, `abort_reason`, `closed_at`, `decisions_expected`, `commits`, `uncommitted_paths`, `description`, `plan`, `agents`, `orchestrator`, `artifacts`.
   - If `phase` is in progress (`starting`, `reviewing`, `aggregating`, `fixing`, `disputed`): **do NOT call `close`**. Report `run_id`, `phase`, agent states, and whether `waiting_for_user` is true (pointing to `rv-<run_id>: orch`), then stop.
   - If `phase == "aborted"`: **do NOT call `close`**. Show `abort_reason` (and `report` via `<runner> report --run "<run_dir>"` if `artifacts.report` is present), tell the user tabs were left open for inspection, print `<runner> close --run <run_dir>`, and stop.
   - Only when `phase == "finished"` → continue.
   - **Notification race note:** `run finish` sends the completion notification slightly before the orchestrator finishes printing the report or appending `exclusive_stopped` to `report.md` (`runner.py:105`, `orchestrator.md:152`). If `artifacts.report` is missing right after `finished_at`, re-check `<runner> report --run "<run_dir>" --json` once before concluding the report is absent or closing tabs.
5. **Fetch artifacts selectively and inspect actual git state (strictly read-only):**
   - Pull only the artifacts present in `artifacts` as clean plain text (if any single output is truncated by the host, re-fetch individual items by `<id>`):
     - `<runner> report --run "<run_dir>"` (if `artifacts.report` is present)
     - `<runner> report --run "<run_dir>" --artifact issues` (if `artifacts.issues` is present)
     - `<runner> report --run "<run_dir>" --artifact decisions` (if `artifacts.decisions` is present)
     - `<runner> report --run "<run_dir>" --artifact fix-reports` (if `artifacts.fix_reports` is non-empty)
     - `<runner> report --run "<run_dir>" --artifact fix-tasks` (if `artifacts.fix_tasks` is non-empty — gives the exact instructions/decisions handed to the fixer, both for legacy runs where `decisions_expected` is `false` and for cross-checking `decisions.md` against what the fixer actually received)
     - If this session lost its prior task context (e.g., after `/clear` or compaction) and `artifacts.plan` is present: `<runner> report --run "<run_dir>" --artifact plan`.
   - **Selective single-reviewer reads (only when warranted):**
     - If any `DISMISSED` item looks suspicious against this session's context, or an entry in `issues`/`decisions` looks ambiguous/incomplete, check the `Found by` column in `issues.md` and `artifacts.reviews` (`collected: true`) and fetch **only** the relevant reviewer profile(s):
       ```bash
       <runner> report --run "<run_dir>" --review "<profile>"
       ```
     - Never load all reviews unconditionally.
   - **Verify actual git changes** (read-only `git -C "<repo>"` commands only — always pass `-C "<repo>"` because explicit `--run` may target another repository; never edit, stage, commit, checkout, stash, or reset):
     - Let `start_ref` be `head` if non-null, else `merge_base`.
     - **In `commits` scope:**
       - Audit **only** the commit hashes listed in `commits` (`git -C "<repo>" show --stat <hash>` and `git -C "<repo>" show <hash>`).
       - If `start_ref` is an ancestor of `HEAD` on `branch`, also check `git -C "<repo>" log --oneline --first-parent <start_ref>..HEAD`: any commit in that range **not** in `commits` must be listed separately as «после прогона (не фиксер)» — never attributed to the fixer.
       - Check that no commit in `commits` touched any path in `uncommitted_paths` (alongside checking `drift`/`drift_status`).
     - **In `worktree` scope, or whenever `report` / `fix_reports` note `applied, not committed` / «применено, не закоммичено»:**
       - Start with `git -C "<repo>" status --short` and `git -C "<repo>" diff --stat`, then inspect `git -C "<repo>" diff -- <paths>` only for the paths and locations named in `issues` / `fix_tasks` / `fix_reports`.
       - Explicitly note to the user that in `worktree` / uncommitted-file mode the fixer's edits live alongside the user's own uncommitted work and cannot be cleanly attributed from `git diff` alone — never claim «фиксер изменил X» based solely on an uncommitted diff.
   - *(Design call: no `herdr agent read` scrollback fallback in the skill. Real runs print 46–90+ lines of wrapped `report.md` after Phase 5 so a 200-line tail rarely reaches Phase 5 anyway, whereas `fix_tasks` headers + `issues.md` + `fix_reports` + `git show` work deterministically even after tabs are closed or restarted, and removing `herdr` from the skill eliminates extra permission prompts.)*
6. **Close the finished run's tabs:**
   - If `no-close` / `keep-open` was requested → skip `close` and note that tabs were left open as requested.
   - Else if `closed_at` is already non-null → skip `close` and note that tabs were already closed at `closed_at` (avoids spurious cross-session errors from `close` on already-closed runs).
   - Else run:
     ```bash
     <runner> close --run "<run_dir>" --json
     ```
   - Always pass the exact `run_dir` from Step 3 (never `latest`) and never pass `--force`.
   - Parse `closed`, `already_closed`, `left_open`, `failed`, `exclusive_stopped`, `exclusive_stopped_while_closing`. If `close` exits non-zero (e.g., wrong herdr session or non-empty `failed`), do **not** drop the audit — surface the error/failed entries verbatim in the final summary.
7. **Deliver the critical audit in Russian:**
   - Compare every notable orchestrator/fixer action against **this session's context** (requirements, architectural choices, non-goals, user preferences discussed earlier in this session) AND against the real diff. If this session has no prior task context (e.g., after `/clear` or compaction), state that explicitly and audit against `description` and `plan` instead:
     1. **Итог и вкладки:** `run_id`, ветка, объём (`commits` / `worktree`), количество коммитов фиксера (отдельно — коммиты «после прогона (не фиксер)», если есть) и/или незакоммиченных правок, статус закрытия вкладок herdr (`closed`, `already_closed`, `left_open`, `exclusive_stopped`, уже закрыты в `closed_at`, или ошибка `close` дословно).
     2. **Оценка действий оркестратора и фиксера:**
        - Коротко: что исправлено по делу (без дословного переписывания таблицы `report.md`).
        - **Расхождения с контекстом этой сессии и сомнительные решения:** решения в AUTO или DISPUTED (особенно при `autodecide`), идущие вразрез с тем, что здесь задумывалось/договаривалось, меняющие контракт/архитектуру/границы задачи, делающие лишний рефакторинг, расходящиеся между `decisions.md` и `fix_tasks` / реальным diff; подозрительные `DISMISSED` (где ревьюер мог быть прав).
        - **Хвосты и предупреждения:** пункты «под вопросом», отложенные по «стоп», неразобранные пункты, `skipped` или «применено, не закоммичено», упавшие ревьюеры (`failed`/`gone`), `drift`, `exclusive_stopped`, любые пересечения коммитов с `uncommitted_paths`.
     3. **Вопросы пользователю (если есть):** конкретные, сфокусированные вопросы по каждому пункту, который стоит подтвердить, откатить или переделать — с короткой рекомендацией. Если всё чисто и полностью согласуется с контекстом сессии, сказать об этом прямо.
   - **Hard rule:** Never edit files, revert commits, or make commits during `/herdr-review:done` — wait for the user's decision.

### 5.4 Cross-References, Docs, and Tests

- `skills/review/SKILL.md` (`## 7. Later`): mention `/herdr-review:done` for auditing what the orchestrator did and closing finished review tabs (keeping «Закрой вкладки ревью» → `close` for tab-only cleanup intact).
- `README.md`:
  - Update skill count ("five Agent Skills") and list `done` in intro, Grok (verify via `grok inspect` whether Grok exposes bare `/done` or only `/herdr-review:done`), Antigravity CLI, Codex (`$herdr-review:done`), and OpenCode (`done` + symlink `ln -s /path/to/herdr-review/skills/done ~/.agents/skills/herdr-review-done`).
  - Add `### done — audit a finished review and close its tabs` under `## Usage`.
  - Document `herdr-review report` (`--json`, `--artifact`, `--review`, `--kind`) under `### The CLI`.
  - Add `decisions.md` to the run-directory artifact list in `### During the run` → **The end**.
- `tests/SMOKE.md`: add item 20 exercising `/herdr-review:done`, `herdr-review report` (`--json`, `--artifact`, `--review`), `decisions.md`, and the in-progress/aborted non-closing guards.
- Automated tests:
  - `tests/unit/test_report.py` (and `tests/unit/test_cli.py`): compact `--json` metadata + `artifacts` index, natural sorting of `fix-auto-report.md` / `fix-2-report.md` / `fix-10-report.md` and `fix_tasks` header extraction (before `## Files changed during the review`), `--artifact` selectors (`report`, `issues`, `decisions`, `plan`, `fix-reports`, `fix-report:<id>`, `fix-tasks`, `fix-task:<id>`) in plain text & `--json`, repeatable `--review <profile>` with `state`/`result_ok`/`collected`, `decisions_expected` detection from `orchestrator.md`, `uncommitted_paths` via `gitutil.status_paths`, symlink rejection (both leaf files and `reviews/`/`plan/` dirs), `O_NOFOLLOW` / non-regular file skipping, 1 MiB truncation cap, resolved `run_dir`, missing `report.md` plain-text fallback (exit 0), missing/corrupt `status.json` (exit 1), kind mismatch with explicit dir (exit 1) vs invalid `--kind` argparse value (exit 2), mutually exclusive `--artifact` + `--review` (exit 2), non-secret `run.json` filtering, and no `HERDR_ENV` requirement.
  - `tests/unit/test_prompts.py`: assert `orchestrator.md` instructs appending Phase 5 disputed analyses before wait/apply (preserving prior entries), using `#N` and `fix-<n>-report.md` in `### Итог`, writing «стоп» and failure/skip stubs to `{RUN_DIR}/decisions.md`, and adding the Red Flags row — while preserving the placeholder set.
  - `tests/unit/test_plugin.py`: add `"done"` to `EXPECTED_SKILLS`, update `AgyValidateTest` skill count to 5, add `test_done_skill_contract` (verifying `report --kind review --json`, `--artifact`, `--review`, `close --run`, `--json` on `close`, `git -C`, `closed_at` skip, read-only/non-closing phase guards, tab-only `close` boundary in frontmatter, and `agy`/sandbox bash-block hygiene), and extend `DocsAgyContractTest` for `/herdr-review:done`, `herdr-review report`, and `skills/done`.
  - `tests/bats/status.bats` (or `tests/bats/report.bats`): end-to-end CLI smoke for `herdr-review report` (text fallback, `report.md`, `--json`, `--artifact`, `--review`, missing run error, invalid `--kind` exit 2).

## 6. What Is Left to the Builder

- Internal helper decomposition inside `herdr_review/report.py` and wiring into `herdr_review/cli.py`.
- Exact Russian wording of `skills/done/SKILL.md` and `prompts/orchestrator.md` additions within the required headings, flags, and safety rules above.
- Whether `tests/bats` tests for `report` live in `tests/bats/status.bats` or a new `tests/bats/report.bats`.
- Exact unit-test class/method layout across `tests/unit/test_report.py`, `tests/unit/test_cli.py`, `tests/unit/test_prompts.py`, and `tests/unit/test_plugin.py`.
