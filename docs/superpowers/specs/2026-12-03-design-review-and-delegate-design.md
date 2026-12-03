# Design: `AgentPool` Core, `/herdr-review:design-review`, and `/herdr-review:delegate`

Date: 2026-12-03
Branch: `feat/design-review-and-delegate`

## 1. Intent and Why

`herdr-review` already solves the hardest problem of running multi-harness coding agents inside herdr (`claude`, `codex`, `grok`, `agy`, `opencode`, `gemini`): profile configuration, secret masking, session settings without destructive permission prompts, startup dialog handling, Codex startup-update recovery, Antigravity (`agy`) sensor tracking, Grok background-task tracking, build-queue serialization, status reporting, and safe tab cleanup.

Today all of that machinery is coupled exclusively to post-implementation code review (`/herdr-review:review`). Two frequent workflows around `superpowers:brainstorming` and `superpowers:writing-plans` cannot reuse it:

1. **Second-opinion design & plan review (`/herdr-review:design-review`)** — While brainstorming or right after writing a design spec and/or implementation plan in one harness (e.g. Claude Code or `agy`), the user wants one or more other models/harnesses in parallel herdr tabs to critique the design (or design + plan, or an unwritten in-chat draft) against the real codebase, and return the findings directly to the calling session so it can triage, apply clear fixes, dismiss false positives, and walk through disputed issues with the user.
2. **Execution delegation (`/herdr-review:delegate`)** — Once the design and plan are ready, the user often wants another harness/model to execute the entire plan in a clean herdr tab using a chosen `superpowers` execution mode (`subagent` or `native`), while keeping the originating session free so the user can later either continue in the delegated tab or return to the original session and report that execution is complete.

Both workflows live inside the existing `herdr-review` plugin and reuse `~/.config/herdr-review/config.yaml` unchanged.

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- Extract a clean, reusable agent-lifecycle core (`session.py` + `pool.py`) out of `launch.py` and `runner.py`, making code review (`review`), design/plan review (`design-review`), and execution delegation (`delegate`) three thin workflow facades on top of it.
- Preserve 100% backward compatibility with existing `config.yaml`, CLI commands (`profiles`, `launch`, `status`, `close`, `exclusive`, `run …`), existing runs on disk, and `/herdr-review:review` + `/herdr-review:auto-decide`.
- Implement `/herdr-review:design-review` (skill + CLI + prompt template) supporting:
  - 1..N parallel reviewers from `config.yaml` profiles,
  - reviewing design doc, plan doc, design + plan together, or an unwritten in-chat draft,
  - working in git repositories (committed or uncommitted files), outside git repositories (greenfield projects), and with files outside the workspace (e.g. Antigravity artifacts or `~/.claude/plans/`),
  - caller-driven waiting, read-only dialog handling, deduplication, codebase verification, direct fixes for clear issues, dismissal explanations, one-by-one disputed triage, and `autodecide` (both at launch and switched mid-review).
- Implement `/herdr-review:delegate` (skill + CLI + prompt template) supporting:
  - launching 1 interactive agent tab with design, plan, caller-summarized session context, and optional extra instructions,
  - explicit execution mode (`subagent` → `superpowers:subagent-driven-development`, `native` → `superpowers:executing-plans`),
  - strict fail-fast behavior if the required `superpowers` skill is unavailable in the target harness,
  - stopping cleanly after plan completion and test verification, before `finishing-a-development-branch`, with a herdr notification,
  - immediate return (fire-and-forget) in the calling session after verifying the delegated agent started working.
- Keep full multi-host skill compatibility (Claude Code, Antigravity CLI `agy`, Grok, Codex, OpenCode), including `agy plugin validate --strict`.

### Non-Goals
- Adding a new config file format or breaking changes to `~/.config/herdr-review/config.yaml`.
- Running `/herdr-review:design-review` through a separate orchestrator tab (the calling session itself owns the brainstorming context and documents).
- Delegating execution without `superpowers` (explicitly refused with an error).
- Automatically committing design/plan edits made during `design-review`.
- Multi-agent parallel execution in `delegate` (delegation targets one profile/tab).

### Anti-Goals (Failure Conditions Even If Technically Working)
- **Silent fallback when `superpowers` is missing in `delegate`:** If the target harness lacks the required `superpowers` skill, the delegated agent must NOT improvise manual plan execution; it must stop immediately without modifying repo files, record failure, notify, and print an explicit error.
- **Auto-closing a delegated tab on completion:** Even when `settings.close_agents_on_finish: true`, `delegate` must NEVER auto-close the delegated tab because the user may continue working directly in that session.
- **Premature branch finishing in `delegate`:** The delegated agent must NOT merge, push, open a PR, delete a branch/worktree, or `git rm docs/superpowers/`.
- **Weakening dialog/permission safety:** Neither `design-review` nor `delegate` may ever auto-answer Claude Code's MCP approval dialog, Claude Code's `--add-dir` trust dialog, or `agy`'s folder trust dialog, nor select `Always allow` in OpenCode or `agy`.
- **Regressing `/herdr-review:review` or `/herdr-review:auto-decide`:** All existing unit and bats behavior for code review must remain intact; launching `design-review` or `delegate` must not break `/herdr-review:auto-decide` on an active code review.

## 3. Constraints

- **Runtime:** Python ≥ 3.11 + PyYAML only (no new third-party dependencies); herdr ≥ 0.9.0 (`HERDR_ENV=1`).
- **Config compatibility:** Reuse existing `profiles`, `presets`, and `settings` in `~/.config/herdr-review/config.yaml` with no required schema additions and no new reserved profile names beyond `orch` and `fixer`.
- **Antigravity (`agy`) plugin rules:**
  - Every `skills/<name>/SKILL.md` body must stay strictly below `24_000` bytes (`AGY_SKILL_MAX_BYTES`).
  - `.antigravity-plugin/plugin.json` has at most 3 `suggestedPrompts`, keeps three-way version/metadata parity with `.claude-plugin/plugin.json` and `herdr_review/__init__.py`, and passes `agy plugin validate --strict`.
  - All skills use `realpath "<skill_dir>/../../bin/herdr-review"` for runner discovery (supporting symlinked skill directories), pass `BypassSandbox: true` when available from the very first check/resolution call, and avoid `$(...)`, backticks, `$HR`, and shell redirections (`<`, `>`) in fenced `bash` blocks so `agy` prefix permission rules match.
- **Multi-host interactive prompts:** Skills use `AskUserQuestion` (Claude Code), `ask_user_question` (Grok), `ask_question` (Antigravity), or plain text on hosts without a question tool, paginating 4 options per page only on hosts with a 4-option cap, and skipping profile pickers when only 1 profile exists.
- **Read-only guarantee for `design-review`:** Reviewers must not modify, move, delete, or create files inside the repository; scratch artifacts stay inside `<run_dir>/scratch/<profile>/` and are removed on `finish`.

## 4. Approaches Considered

*(Pure-skill direct `herdr` calls without Python CLI support were rejected up front: they lose `config.yaml` profiles, secret masking, harness session configs, dialog refusals, Codex update recovery, and exceed the 24 KB skill budget.)*

1. **Unified `Runner` with `run_kind` branches + extracted startup helper:** Extract startup helpers from `launch.py` and parameterize the existing 1549-line `Runner` in place on `run_kind`. Lowest initial diff, but grows an already-large monolithic `runner.py` with cross-workflow conditionals.
2. **Independent `design_review.py` and `delegate.py` modules over low-level primitives:** Leave `launch.py` and `runner.py` untouched and implement separate wait/collect/close loops using `herdr.py`/`kinds.py`/`agy.py`/`dialogs.py`. Zero risk to `review`, but duplicates complex harness-monitoring logic (Codex update recovery, `agy` sensor confirmation/busy grace, Grok background status, safe `close`), causing drift whenever a harness updates.
3. **Refactor shared lifecycle into `session.py` + `AgentPool` (`pool.py`), with three thin workflow facades (Chosen):** Extract run setup/preflight into `session.py` and universal agent-pool lifecycle (placement, startup, dialog handling, Codex startup-update recovery, observation, background tracking, waiting, prompting, failing, notifying, safe closing) into `pool.py`. Implement `review` (`launch.py` + `runner.py`), `design-review` (`design_review.py`), and `delegate` (`delegate.py`) as focused workflow facades over the same core.

**Why Approach 3 was chosen:** The user prioritized clean long-term architecture over minimal initial diff ("я бы пошёл по пути 3, я никуда не тороплюсь"). Separating the harness-lifecycle mechanics from workflow policy eliminates duplication without turning `runner.py` into a multi-mode monolith, while keeping `Runner` and `launch.py` backward-compatible for all existing tests and callers.

## 5. Architecture and Module Design

### 5.1 Module Map

```
herdr_review/
  config.py         # Unchanged schema & validation
  herdr.py          # Unchanged herdr CLI client
  dialogs.py        # Unchanged dialog recognition & startup resolution
  exclusive.py      # Unchanged machine-wide build queue
  gitutil.py        # Unchanged git helpers
  render.py         # Unchanged template renderer
  sensor.py         # Unchanged agy status-line sensor
  kinds.py          # Extended: interactive=True mode for opencode
  agy.py            # Extended: delegate_rules() / extra_allow in prepare()
  layout.py         # Extended: plan_peer_grid(n) for grid without orchestrator pane
  status.py         # Extended: PHASES adds "delegated", "failed"; run_kind metadata
  session.py        # NEW: preflight, workspace root (optional git), run dir, profile/harness prep,
                    #      external file staging, secrets/logging, latest & latest-<kind> symlinks
  pool.py           # NEW: AgentPool — tab/pane placement, labeling by tab_prefix, agent start,
                    #      Codex update recovery, agy/grok/queue observation, wait, prompt, fail,
                    #      notify, collect-file loop, safe close, scratch cleanup
  scope.py          # Code-review scope helpers + kind_rules() extended with "delegate" role
  launch.py         # Thin code-review launcher facade over session.py (re-exports legacy helpers)
  runner.py         # Thin code-review Runner facade over pool.py (re-exports legacy symbols)
  design_review.py  # NEW: DesignReviewOptions, launch_design_review(), DesignReviewWorkflow
  delegate.py       # NEW: DelegateOptions, launch_delegate(), DelegateWorkflow
  cli.py            # Extended: `design-review`, `delegate`, kind-aware `run`/`status`/`close`
```

### 5.2 Run Kinds, Prefixes, Phases, and `latest` Symlinks

| `run_kind` | `run_id` prefix | Tab label prefix | Phases | `close_agents_on_finish` honored? |
|---|---|---|---|---|
| `"review"` (default for legacy runs lacking `run_kind`) | `hr` (`hrxxxx`) | `rv` (`rv-hrxxxx: …`) | `starting`, `reviewing`, `aggregating`, `fixing`, `disputed`, `finished`, `aborted` | Yes |
| `"design-review"` | `dr` (`drxxxx`) | `dr` (`dr-drxxxx: …`) | `starting`, `reviewing`, `aggregating`, `disputed`, `finished`, `aborted` | Yes |
| `"delegate"` | `dl` (`dlxxxx`) | `dl` (`dl-dlxxxx: …`) | `starting`, `delegated`, `finished`, `failed`, `aborted` | **Never** (tab stays open for user continuation) |

- **Tab ownership check (`_check_tab`):** Checks `label.startswith(f"{tab_prefix}-{run_id}:")` where `tab_prefix` comes from `run.json` (defaulting to `"rv"` for older runs without `tab_prefix`).
- **Workspace resolution:**
  - `review` requires a git repository (`require_git=True`).
  - `design-review`, `delegate`, `status`, and `close` try `gitutil.repo_root(cwd)` and fall back to `cwd.resolve()` when outside a git repo (`require_git=False`). `project_slug(workdir)` works identically on any directory.
  - `run.json` stores `"repo": str(workdir)` (for backward compatibility with `recorded_repo()` and `status.json`) and `"is_git": bool`.
- **Symlinks under `<runs_dir>/<project_slug>/`:**
  - `latest` → always updated to the newest successfully launched run of any kind in that project (so `herdr-review status` and `herdr-review close` immediately refer to whichever command the user ran last).
  - `latest-<run_kind>` (`latest-review`, `latest-design-review`, `latest-delegate`) → updated alongside `latest` for the corresponding kind.
  - `status` and `close` accept an optional `--kind review|design-review|delegate`: without `--kind`, `latest` is resolved; with `--kind <k>`, `latest-<k>` is resolved (falling back to checking `latest`'s `run_kind` for pre-upgrade runs).
  - `/herdr-review:auto-decide` calls `"<runner>" status --kind review --json` so an intervening `design-review` or `delegate` run never hides an active code review.
- **Unfinished-run warnings:** `_unfinished_runs()` considers phases not in `("finished", "aborted", "failed")` unfinished.

### 5.3 Shared `session.py` Responsibilities

- `check_herdr_env(herdr, environ, runner_path)`: validates `HERDR_ENV == "1"`, `HERDR_WORKSPACE_ID`, `herdr.status_ok()`, and `runner_path.is_file()`.
- `resolve_workspace(cwd, *, require_git: bool) -> tuple[Path, bool]`.
- `new_run_id(prefix: str = "hr", rng=None) -> str`.
- `basename_slug(root: Path) -> str` and `project_slug(root: Path) -> str` (re-exported from `launch.py`).
- `stage_file(path: Path, workdir: Path, run_dir: Path, subdir: str, label: str | None = None) -> tuple[Path, bool]`: if `path.resolve()` is inside `workdir.resolve()`, returns `(path.resolve(), False)`; otherwise copies it into `run_dir / subdir / <unique-name>` (preserving extension and avoiding basename collisions when multiple external files share a name) and returns `(copy_path, True)`.
- `stage_text(text: str, run_dir: Path, rel_path: str) -> Path`: writes inline draft/context text into `run_dir` with mode `0o600` (inside `0o700` `run_dir`).
- `prepare_agents(...)`: validates executables in PATH, validates `agy` `--settings`, computes `startup_args` (including `agy.prepare(...)`), writes `opencode.json` if needed (strict mode for `review`/`design-review`; interactive mode for `delegate`), collects secret values for `Herdr.mask_values`, builds base environment and launch env propagation (`LAUNCH_ENV_PREFIX`), and logs omitted `--add-dir` flags.
- `start_single_tab_agent(...)`: shared synchronous helper for launching a single top-level tab (`review`'s orchestrator and `delegate`'s worker): creates tab, starts agent, runs `mcp_check` / `resolve_startup_dialog` (never answering Claude MCP, Claude `--add-dir`, or `agy` trust), guards `agy` against prompting into a confirmation dialog (`_refuse_into_dialog`), submits terminal prompt with one stall retry, and raises a structured error leaving the tab open for inspection on failure.
- `update_latest_links(project_dir, run_dir, run_kind)`.

### 5.4 Shared `AgentPool` (`pool.py`) Responsibilities

`AgentPool` encapsulates the agent-pool engine currently in `runner.py`:

- **Initialization:** takes `(run_dir, status, run_meta, herdr, poll_sec, clock, sleep, wall_clock, interactive_opencode=False)`.
- **Tab / pane placement:**
  - `place_tabs(specs, role, label_of, result_file_of, *, focus=False)` with automatic rollback on creation failure.
  - `place_grid(specs, role, *, root_tab, root_pane, result_file_of)` using `layout.plan_grid(n)` when an existing orchestrator pane anchors the grid, OR `place_peer_grid(specs, role, label_of, result_file_of)` using `layout.plan_peer_grid(n)` when there is no orchestrator pane: creates one container tab labeled `<tab_prefix>-<run_id>: review` (stored in `status.json` as `grid_tab`) for the first reviewer and splits it into equal rows/columns for the remaining `n - 1` reviewers (if `n == 1`, creates 1 tab with 0 splits). In peer-grid mode, per-agent state suffixes (` ⏳`, ` ✓`, ` ✗`, ` ❓`) update each reviewer's pane label via `pane_rename`, keeping the container tab's `<tab_prefix>-<run_id>:` prefix intact for `_check_tab` ownership checks.
- **Agent lifecycle:**
  - `start_agent(name, spec, pane)` — including startup dialog resolution and Codex startup-update baseline/tracking for any Codex agent whose role uses automated prompt delivery (`reviewer`, `design-reviewer`).
  - `send_prompt(name, prompt_file, *, generation=None)` and `prompt(name, file=None, retry=False)` — guarded by `_prompt_transaction`, `PROMPT_REFUSED_STATES`, `_held_by_dialog` (`agy`), and Codex generation/restart locks.
  - `observe(name)` — refreshes state from `herdr.agent_get`, handles Codex update timeout/recovery, `agy` sensor `confirm` and `busy_line`, Grok background status line, build-queue wrapper registry, and `BUSY_GRACE_SEC` / `SCREEN_BUSY_LIMIT_SEC`.
  - `wait(names)` — polling loop returning `state_change`, `blocked`, `settled`, or `checkin` with `screen_changed`, `since_sec`, `background`, `codex_update_pending`, `codex_restart_pending`.
  - `collect_results(names, validator, *, retry_builder)` — observes quiet agents, validates each agent's `result_file` via `validator(Path) -> tuple[bool, str]`, sends one automatic retry prompt on invalid/missing output, marks `collected` or `failed`.
  - `fail(name, reason)` — transitions agent to `failed` and stops its build-queue holder if any.
  - `notify(title, body=None, sound=None, *, relabel_target=None)` — sends herdr notification and updates `waiting_for_user` (+ ` ❓` label when `sound == "request"`).
  - `stop_queue_holder(agent=None)` and `remove_scratch()`.
  - `close(force=False, environ=None, *, closable_phases=("finished", "aborted", "failed"))` — checks herdr session, verifies `tab_prefix` ownership on every tab, reloads across concurrent rounds, closes caller's own tab last, stops build-queue holders, and cleans up `scratch/`. For runs with `grid_tab` (peer-grid `design-review` without an orchestrator tab), both `close()` and `finish()` (when `close_agents_on_finish` is true) close `grid_tab` once (checked against `tab_prefix`), closing all reviewer panes cleanly without leaving an empty tab.

### 5.5 Harness-Specific Adjustments (`kinds.py`, `agy.py`, `scope.py`)

- **`opencode` (`kinds.py`):**
  - `opencode_config(run_dir, *, interactive: bool = False)`:
    - `interactive=False` (`review`, `design-review`): unchanged — allows `<run_dir>/*`, denies `.env`/`.env.*` reads (keeping `.env.example`), denies `question`.
    - `interactive=True` (`delegate`): allows `<run_dir>/*` only; leaves `question` and `.env` rules at OpenCode's defaults so the user can interact with the delegated session normally.
  - `startup_env("opencode", run_dir, *, interactive: bool = False)`:
    - `interactive=False`: sets `OPENCODE_CONFIG` and `OPENCODE_DISABLE_PROJECT_CONFIG=1` (unchanged).
    - `interactive=True`: sets `OPENCODE_CONFIG` only — does NOT set `OPENCODE_DISABLE_PROJECT_CONFIG=1`, so project skills, `AGENTS.md`, and repo config load normally in the delegated session.
- **`agy` (`agy.py` + `scope.py`):**
  - `agy.delegate_rules(runner)` returns allow rules for the runner calls a delegated `agy` agent makes on completion/error: `command("<runner> run finish")`, `command(<runner> run finish)`, `command("<runner> run fail")`, `command(<runner> run fail)`, `command("<runner> run notify")`, `command(<runner> run notify)` (never `exclusive`).
  - `agy.prepare(..., orchestrator: bool = False, extra_allow: Sequence[str] = ())` merges `extra_allow` into `permissions.allow` via `_permissions()`, preserving user and profile permission rules.
  - `scope.kind_rules("agy", "delegate", runner_path)` renders a concise `prompts/agy-delegate.md` block instructing a delegated `agy` agent to pass `BypassSandbox: true` for `"{RUNNER}" …`, `git add`, `git commit`, `herdr …`, and commands needing network/outside-sandbox access, and to run `"{RUNNER}" …` commands as written (no `$()`, backticks, or redirections) and read `CLAUDE.md` / `.claude/rules/`.
- **`claude` (`kinds.py`):**
  - Unchanged for all three workflows: session-only `--settings` grants `enableAllProjectMcpServers: true`, `attribution.commit: ""`, and `permissions.additionalDirectories: [<runs_dir>]`, and strips redundant `--add-dir` for `<runs_dir>`.

## 6. Feature 1: `/herdr-review:design-review`

### 6.1 CLI Interface

```bash
herdr-review design-review \
  [--preset NAME | --reviewers p1,p2] \
  [--design PATH] \
  [--plan PATH] \
  [--draft TEXT | --draft-file PATH] \
  [--context TEXT | --context-file PATH] \
  [--focus TEXT] \
  [--autodecide | --no-autodecide] \
  [--layout tabs|grid] \
  [--json]
```

**Validation rules:**
- Reviewers resolved from `--reviewers`, else `--preset`, else `presets.default.reviewers` (error if none, duplicate profiles, unknown profile, or zero usable executables in PATH; missing executables among multiple reviewers are skipped with a warning, matching `launch`).
- At least one review target must be provided (`--design`, `--plan`, `--draft`, or `--draft-file`).
- `--draft` and `--draft-file` are mutually exclusive; `--context` and `--context-file` are mutually exclusive.
- Any given file path (`--design`, `--plan`, `--draft-file`, `--context-file`) must exist and be a regular file (resolved relative to `cwd` after `expanduser()`).

**Execution & output:**
- `launch_design_review()` creates `<runs_dir>/<project_slug>/<timestamp>-<run_id>` (`run_id = drXXXX`), stages any external files into `<run_dir>/docs/`, writes inline `--draft` → `<run_dir>/docs/draft.md` and inline `--context` → `<run_dir>/docs/context.md`, renders `prompts/design-reviewer.md` per reviewer into `<run_dir>/prompts/<profile>.md`, writes `run.json` (`run_kind: "design-review"`, `tab_prefix: "dr"`, `reviewers`, `docs`, `autodecide`, `layout`, `checkin_sec`, `close_agents_on_finish`, `herdr_session`, `herdr_socket_path`, `workspace_id`, `runner`) and `status.json`, updates `latest` and `latest-design-review`, and **immediately places and starts all reviewers via `AgentPool`** (tabs `dr-<run_id>: <profile> ⏳`, or one peer-grid tab `dr-<run_id>: review` when `layout=grid`).
- Prints a summary (or `--json` payload with `run_id`, `run_dir`, `reviewers`, `skipped`, `layout`, `autodecide`, `docs`, `agents`, `warnings`, `hints`) and exits 0.

### 6.2 `DesignReviewWorkflow` (`run …` Subcommands)

`cmd_run` inspects `run.json["run_kind"]` and dispatches to `DesignReviewWorkflow` for `"design-review"`:
- `run wait [--agent NAME]` → delegates to `AgentPool.wait()`.
- `run collect` → delegates to `AgentPool.collect_results(validator=check_design_review_file)` (no git drift check; returns `collected`, `pending`, `failed`, `drift: false`, `drift_status: ""`).
- `run prompt NAME [--file PATH] [--retry]` → delegates to `AgentPool.prompt()`.
- `run fail NAME --reason TEXT` → delegates to `AgentPool.fail()`.
- `run autodecide` → flips `autodecide: true` and `autodecide_switched_at` in `status.json` (one-way, idempotent).
- `run notify --title … [--body …] [--sound …]` → delegates to `AgentPool.notify()`.
- `run phase NAME` → updates phase (`reviewing`, `aggregating`, `disputed`).
- `run finish` → marks `phase: "finished"`, clears `waiting_for_user`, sends herdr notification (`herdr-review: дизайн-ревью готово`, body `<run_id>: отзывов <N>`), stops any build-queue holder, closes reviewer tabs/panes ONLY if `close_agents_on_finish` is true, and removes `scratch/`. (Does NOT touch git commits.)
- `start-reviewers` and `start-fixer` return a clear `RunnerError` on a `design-review` run.

### 6.3 Reviewer Prompt (`prompts/design-reviewer.md`) & Validation

- **Context block:** workspace directory, reviewer profile, design doc / draft reference, plan doc reference (or `(not provided)`), session context reference (or `(not provided)`), focus / user notes (or `(not provided)`).
- **Hard rules:** strictly read-only on the workspace (same repository protection, scratch-dir rule, `git clone` rule, no questions, write to `{RESULT_PATH}` and reply `DONE`). Reviewers read the referenced design/plan files directly from disk (committed or uncommitted — unlike code-review `commits` scope, uncommitted design/plan files are the target). Heavy commands (if any verification tests are run) go through `{EXCLUSIVE_RULES}`, plus `{KIND_RULES}` for `agy`.
- **Review focus:**
  1. **Codebase Reality:** check referenced files, symbols, signatures, configs, tests, and conventions against the actual repository; flag contradictions, missing hooks, and duplicated mechanisms.
  2. **Architecture & Failure Modes:** edge cases, concurrency/races, security/permissions, backward compatibility, operational failure modes, unnecessary complexity / YAGNI.
  3. **Completeness & Ambiguity:** underspecified interfaces, missing error handling, places a builder would have to guess incorrectly.
  4. **Plan Consistency (when a plan is provided):** every design requirement covered by tasks; valid task ordering and interface contracts; real file paths and verification commands; no hidden dependencies or untestable steps.
  5. **Respect Settled Decisions:** do not nitpick prose style or reopen explicit user requirements/constraints from the session context unless there is a concrete technical flaw.
- **Output format (strict, validated by `check_design_review_file`):**
  - `### Strengths`
  - `### Critical Issues` (required)
  - `### Important Issues` (required)
  - `### Minor Issues` (required)
  - `### Assessment` (required, with `**Ready to proceed:** [Yes / No / With fixes]` and `**Reasoning:** [...]`, checked against `design-reviewer.md` template filler lines so unedited placeholders are rejected).

### 6.4 Skill Behavior (`skills/design-review/SKILL.md`)

1. **Preconditions & runner discovery:** Identical contract to `skills/review/SKILL.md` (`HERDR_ENV=1`, `realpath`, `BypassSandbox: true`, no `$()`/backticks/redirections).
2. **Read config:** `"<runner>" profiles --json`.
3. **Parse arguments:**
   - Bare profile names (`codex`, `codex,grok`) or `reviewers=a,b` or a preset name from `presets` (uses its `reviewers` list).
   - `autodecide` (or `no-autodecide`), `layout=tabs|grid`.
   - Explicit file paths pointing to design/plan docs.
   - Any remaining text → `--focus`.
4. **Interactive questions (only when unspecified):**
   - If no reviewers/preset were named:
     1. Reviewers — multi-select over `profiles` (mark members of `presets.default.reviewers` with ★ if present; skip if only 1 profile exists).
     2. Autodecide — «да / нет» (default from `settings.autodecide`).
   - Target selection:
     - Auto-detect design and plan paths from the current session context (or args).
     - If both a design doc and a plan doc exist and the user didn't specify which (e.g. didn't say «дизайн» or «план» or pass explicit paths), ask one single-choice question: «Только дизайн» / «Дизайн и план» / «Только план».
     - If neither file exists yet (early brainstorming): write the current design draft & key discussion points to a draft file (e.g., conversation scratch dir on `agy`, or pass inline `--draft` / temp file) — never writing temporary draft files into the user's repository.
     - Capture any important settled decisions/constraints not yet in the document into `--context` / `--context-file`.
5. **Launch & wait loop (caller-driven):**
   - Run `"<runner>" design-review ... --json`. Wait for completion if backgrounded.
   - Loop `"<runner>" run wait --run "<run_dir>"` and `"<runner>" run collect --run "<run_dir>"` until `settled: true` and `pending` is empty.
   - Handle `blocked` / `blocked-start`, `working` + `background`, `codex_update_pending`, `codex_restart_pending`, stuck `working`, `unknown`, `gone`, `failed` using the exact same read-only reviewer rules as `orchestrator.md` (never answering Claude MCP, Claude `--add-dir`, or `agy` trust; never picking `Always allow` in OpenCode or `agy`; refusing repository writes; confirming read-only reads, writes to `reviews/<profile>.md` / `scratch/<profile>/`, and wrapped heavy commands).
   - If zero reviewers were collected, explain each failure reason, call `run finish`, and stop.
6. **Triage and apply (in the calling session):**
   - Call `run phase aggregating --run "<run_dir>"`.
   - Read every collected review file in `<run_dir>/reviews/`.
   - Deduplicate findings across reviewers (preserving profile attribution).
   - Verify each finding against the **real codebase** and the **brainstorming context / documents**.
   - Classify each issue into:
     - **AUTO** (clearly valid, one reasonable fix) → apply directly to the design/plan file(s) with no auto-commit, or update the in-chat draft/decisions if reviewing an unwritten draft.
     - **DISMISSED** (false positive, misread codebase, or contradicts settled constraint without technical flaw) → drop with a concrete 1-line explanation in Russian.
     - **DISPUTED** (valid concern, multiple reasonable approaches or real tradeoff/decision for the user) → handle one at a time.
   - Print a Russian summary table (counts, what was fixed right away, and each DISMISSED item with its justification).
   - If `DISPUTED > 0`:
     - Call `run phase disputed --run "<run_dir>"`.
     - Present **one disputed issue at a time** in Russian: `Суть замечания`, `Анализ`, `Варианты решения` (pros & cons for each), `Рекомендация` (one clear choice + why).
     - **When `autodecide` is off:** call `run notify --title "herdr-review: дизайн-ревью" --body "Спорное i/D: <title>" --sound request --run "<run_dir>"`, present the single issue, and wait for the user's answer (variant letter, custom variant, «не исправлять», «стоп», or «авто» / «дальше сам»). On «авто» / «дальше сам», call `run autodecide --run "<run_dir>"` and resolve this and all remaining disputed issues via the autodecide branch. On «стоп», record remaining disputed issues as deferred with recommendations and proceed to finish. Otherwise apply the chosen fix to the file/draft and move to the next disputed issue.
     - **When `autodecide` is on:** add `### Проверка решения` (strongest counter-argument and why the pick holds, or switch variant; mark «под вопросом» if unsure), apply the decision to the file/draft, and continue through all remaining disputed issues.
7. **Report and finish:**
   - Write `<run_dir>/report.md` in Russian (reviewers, findings table with final status, modified files, deferred/uncertain items).
   - Call `"<runner>" run finish --run "<run_dir>"`.
   - Print the concise final summary in Russian, including `herdr-review close --run "<run_dir>"` if reviewer tabs stayed open.

## 7. Feature 2: `/herdr-review:delegate`

### 7.1 CLI Interface

```bash
herdr-review delegate \
  --profile NAME \
  --mode subagent|native \
  --plan PATH \
  [--design PATH] \
  [--context TEXT | --context-file PATH] \
  [--instructions TEXT] \
  [--focus] \
  [--json]
```

**Validation rules:**
- `--profile` must exist in `config.yaml` and its executable (`kind`) must be in PATH; if `kind == "agy"`, its profile `--settings` is validated upfront.
- `--mode` is required and must be `"subagent"` or `"native"`.
- `--plan` is required and must point to an existing file.
- `--design` (optional) and `--context-file` (optional) must point to existing files when provided; `--context` and `--context-file` are mutually exclusive.

**Execution & output:**
- `launch_delegate()` creates `<runs_dir>/<project_slug>/<timestamp>-<run_id>` (`run_id = dlXXXX`), stages external `--design` / `--plan` / `--context-file` into `<run_dir>/docs/`, writes inline `--context` to `<run_dir>/docs/context.md`, prepares interactive-friendly harness config (`opencode` interactive mode; `agy` session settings with `delegate_rules(runner_path)`), renders `prompts/delegate.md` to `<run_dir>/handoff.md`, writes `run.json` (`run_kind: "delegate"`, `tab_prefix: "dl"`, `mode`, `skill`, `worker`, `docs`, `herdr_session`, `herdr_socket_path`, `workspace_id`, `runner`) and `status.json`.
- Creates 1 tab `dl-<run_id>: <profile>` in `workdir` (current branch/worktree!), starts the agent via `session.start_single_tab_agent()`, resolves trust dialogs (refusing Claude MCP, Claude `--add-dir`, `agy` trust), sends `Read <run_dir>/handoff.md and follow it exactly.`, verifies the agent started working (with `agy` confirmation guard + single stall retry), sets phase `"delegated"` and agent state `"working"`, updates `latest` and `latest-delegate`, focuses the tab only if `--focus`, prints summary (run dir, agent name, tab, profile, mode, skill, focus/status/close hints), and exits 0. On startup failure after tab creation, marks `status.json` `"aborted"` with `abort_reason`, leaves `latest` untouched, leaves the tab open for inspection, and prints `Run directory: <run_dir>` (matching `launch.py`).

### 7.2 `DelegateWorkflow` (`run …`, `status`, `close`)

- `run finish`: marks `phase: "finished"`, sets agent state `"done"`, relabels tab `dl-<id>: <profile> ✓`, sends herdr notification (`herdr-review: план выполнен`, body `<run_id> (<profile>): готово`, `sound="done"`). **Never closes the tab**, regardless of `settings.close_agents_on_finish`.
- `run fail NAME --reason TEXT`: marks agent `"failed"` with reason, relabels tab `dl-<id>: <profile> ✗`, sets `phase: "failed"`, clears `waiting_for_user`.
- `run notify --title … [--body …] [--sound …]`: sends herdr notification; on `sound == "request"` sets `waiting_for_user: true` and relabels tab `dl-<id>: <profile> ❓`.
- `status`: when called on a `delegate` run in `"delegated"` phase from the same herdr session (and herdr is reachable), performs a live `AgentPool.observe()` refresh of the delegated agent before printing/returning JSON, so `status` always reflects live `working` / `blocked` / `idle` / `done` / `gone` state without changing `phase` (only `run finish`, `run fail`, or `close --force` changes `phase`). Falls back cleanly to stored `status.json` if outside herdr or herdr is unreachable.
- `close`: checks herdr session and `dl-<id>:` tab label ownership; refuses while `phase == "delegated"` unless `--force`; closes cleanly when `phase` is `"finished"`, `"failed"`, `"aborted"`, or `--force`.
- Unsupported `run` subcommands (`start-reviewers`, `start-fixer`, `collect`, `autodecide`) raise a clear `RunnerError`.

### 7.3 Handoff Prompt (`prompts/delegate.md`)

1. **Mandatory Precondition — `superpowers` Availability Gate (FIRST action before any repo edit):**
   - Names the exact required skill: `superpowers:subagent-driven-development` (for `subagent`) or `superpowers:executing-plans` (for `native`).
   - Instructs the agent to verify whether that skill is installed/available in its harness.
   - **If unavailable:**
     - Do NOT implement any part of the plan. Do NOT edit or create repository files. Do NOT fall back to manual execution.
     - Run `"{RUNNER}" run fail {AGENT_NAME} --reason "superpowers unavailable: {SKILL_NAME}" --run "{RUN_DIR}"`.
     - Run `"{RUNNER}" run notify --title "herdr-review: ошибка делегирования" --body "{SKILL_NAME} не найден в {PROFILE}" --sound request --run "{RUN_DIR}"`.
     - Print a clear error message in Russian explaining that execution was aborted because `{SKILL_NAME}` is not installed in this harness, and stop immediately.
2. **Documents and Context:**
   - Workspace: `{WORKDIR}`
   - Execution mode & skill: `{MODE}` → `{SKILL_NAME}`
   - Design document: `{DESIGN_REFERENCE}`
   - Implementation plan: `{PLAN_REFERENCE}`
   - Session context: `{CONTEXT_REFERENCE}`
   - Extra user instructions: `{INSTRUCTIONS}`
3. **Execution Instructions:**
   - Read the design document, plan document, and session context in full.
   - Invoke `{SKILL_NAME}` immediately and execute the full plan continuously without pausing to ask whether to start or continue between tasks.
4. **Completion Boundary (Explicit Override):**
   - Complete every task, task review (in `subagent` mode), final whole-branch review, and full test suite verification.
   - **Stop BEFORE `superpowers:finishing-a-development-branch`:** do NOT merge, push, open a PR, delete the branch/worktree, or `git rm docs/superpowers/`.
   - Run `"{RUNNER}" run finish --run "{RUN_DIR}"`.
   - Print a concise Russian summary (implemented scope, commits created, verification results, any rulings or deferred minors) and wait for the user.
5. **Harness Rules (`{KIND_RULES}`):**
   - For `agy`: `prompts/agy-delegate.md` (use `BypassSandbox: true` for `"{RUNNER}" …`, `git add`, `git commit`, `herdr …`, and network/external commands; no shell wrappers on runner calls; read `CLAUDE.md` and `.claude/rules/`).

### 7.4 Skill Behavior (`skills/delegate/SKILL.md`)

1. **Preconditions & runner discovery:** Same contract as all other skills (`HERDR_ENV=1`, `realpath`, `BypassSandbox: true`, no shell wrappers).
2. **Read config:** `"<runner>" profiles --json`.
3. **Parse arguments:**
   - Profile name matching `profiles` (or `profile=<name>`).
   - Mode: `subagent` / `subagent-driven` / `sdd` → `subagent`; `native` / `inline` / `executing-plans` → `native` (or `mode=subagent|native`).
   - `focus` → passes `--focus`.
   - Explicit paths for design/plan.
   - Remaining free text → `--instructions`.
4. **Interactive questions (only for missing required fields):**
   - If profile not provided → single-select over `profiles` (skip if only 1 profile exists, stating which one is used).
   - If mode not provided → single-select:
     - `subagent` (`superpowers:subagent-driven-development`)
     - `native` (`superpowers:executing-plans`)
5. **Identify documents & summarize session context:**
   - Locate plan file (required) and design file (expected, optional if none exists) from session context or args. If plan file is unknown, ask the user for its path before proceeding.
   - Summarize relevant session context not captured in the docs (key rationale, rejected alternatives, edge cases, caveats) into `--context` or `--context-file` (written outside the repository, e.g., conversation scratch dir on `agy`).
6. **Launch & finish turn:**
   - Run `"<runner>" delegate …`. Wait if backgrounded.
   - Exit 0 → display the printed summary (run dir, tab, agent name, mode, focus/status/close commands) and remind the user they can continue in the new tab or return here once finished; end turn immediately.
   - Exit 1 → print stderr verbatim + same safe failure handling as `skills/review/SKILL.md` (read visible screen on unknown dialog without pressing keys; never `herdr agent prompt` an `agy` agent).

## 8. Plugin Metadata, Documentation, and Testing

- **Manifests:**
  - Update `.claude-plugin/plugin.json`, `.antigravity-plugin/plugin.json`, and `herdr_review/__init__.py` description & version (bump to `0.9.0` at release time or keep consistent across all three).
  - Update `.antigravity-plugin/plugin.json` `suggestedPrompts` (capped at 3) to:
    `["/herdr-review:review default", "/herdr-review:design-review", "/herdr-review:delegate"]`.
- **Docs:**
  - Update `README.md` with installation symlinks (for Codex/OpenCode), usage sections for `design-review` and `delegate`, CLI reference, and troubleshooting notes.
  - Extend `tests/SMOKE.md` with end-to-end real-herdr smoke checks for `/herdr-review:design-review` (parallel reviewers, draft mode, disputed triage) and `/herdr-review:delegate` (`subagent`/`native`, missing-`superpowers` error stop, post-finish tab preserved).
- **Tests:**
  - All existing unit tests (`tests/unit/test_*.py`) and bats tests (`tests/bats/*.bats`) must pass without losing coverage.
  - New unit test modules:
    - `test_session.py` (workspace resolution with/without git, file staging + collision handling, latest + per-kind symlinks, single-tab agent startup & dialog refusals)
    - `test_pool.py` (`AgentPool` placement including `plan_peer_grid`, `tab_prefix` ownership checks, observation, waiting, result collection with custom validators, closing)
    - `test_design_review.py` (CLI parsing, validation, launch + start, `run collect`/`wait`/`autodecide`/`finish`, non-git directory, external & draft inputs, `close_agents_on_finish`)
    - `test_delegate.py` (CLI parsing, validation, interactive `opencode` config, `agy` delegate allow rules, launch & prompt delivery, `run finish` never closing tab, `run fail`, live `status` refresh, `close` guard)
  - Extend `test_prompts.py` (`design-reviewer.md`, `delegate.md`, `agy-delegate.md` placeholder sets & critical rule assertions), `test_plugin.py` (4 skills, `agy plugin validate --strict`, `BypassSandbox` + `realpath` + `< 24 KB` + no shell wrappers across all 4 skills), `test_cli.py` (`--kind` status/close resolution, non-git `status`/`close`), `test_layout.py` (`plan_peer_grid`), and bats e2e tests with `fake-herdr`.

## 9. Decisions Made by User vs Left to Builder

### Explicitly Decided by User
- Two new skills in `herdr-review`: `design-review` and `delegate` (naming approved).
- `design-review` supports both files (design / plan / design+plan) and unwritten in-chat drafts, runs 1..N reviewers in parallel herdr tabs, returns results to the calling session, fixes clearly valid items, dismisses invalid items with explanations, handles disputed items one by one with options & recommendation, and supports `autodecide` (at launch or mid-flow).
- `delegate` transfers design, plan, context, and optional instructions to a new herdr tab, runs via `superpowers` with explicit mode choice (`subagent` vs `native`), stops with an error without executing if `superpowers` is unavailable, stops before branch finishing so the user can continue in either tab, and leaves the originating session free after launch.
- Architectural approach: Approach 3 (`AgentPool` core + three thin workflow facades), single branch (`feat/design-review-and-delegate`) via `git switch -c`.

### Left to the Builder
- Exact internal class/method names and helper signatures inside `session.py`, `pool.py`, `design_review.py`, and `delegate.py`, provided public CLI flags, `run.json`/`status.json` semantics, and backward compatibility with existing `Runner`/`launch` imports are preserved.
- Exact `plan_peer_grid(n)` split geometry (any balanced row/column split of equal-ish panes for `n >= 2`).
- Exact Russian/English wording of CLI human-readable output and prompts, provided every required rule, placeholder, heading, and safety constraint in Sections 5–7 is enforced and covered by tests.
- Staging filename deduplication scheme inside `<run_dir>/docs/` for external files with colliding basenames.
- Exact bats scenario organization and test helper layout.
