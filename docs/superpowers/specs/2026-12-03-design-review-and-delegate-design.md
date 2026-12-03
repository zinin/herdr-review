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
- Extract a clean, reusable agent-lifecycle core (`session.py` + `pool.py`) out of `launch.py` and `runner.py`, making code review (`review`), design/plan review (`design-review`), and execution delegation (`delegate`) three thin workflow facades on top of it (`class Runner(AgentPool)`, `class DesignReviewWorkflow(AgentPool)`, `class DelegateWorkflow(AgentPool)`).
- Preserve 100% backward compatibility with existing `config.yaml`, CLI commands (`profiles`, `launch`, `status`, `close`, `exclusive`, `run …`), existing runs on disk, existing white-box unit tests, and `/herdr-review:review` + `/herdr-review:auto-decide`.
- Implement `/herdr-review:design-review` (skill + CLI + prompt templates) supporting:
  - 1..N parallel reviewers from `config.yaml` profiles,
  - reviewing design doc, plan doc, design + plan together, or an unwritten in-chat draft,
  - working in git repositories (committed or uncommitted files), outside git repositories (greenfield projects, refusing `/` and `$HOME`), and with files outside the workspace (e.g. Antigravity artifacts or `~/.claude/plans/`),
  - caller-driven waiting, single-source-of-truth read-only dialog handling (`prompts/supervise-reviewers.md` rendered into both `orchestrator.md` and `<run_dir>/caller.md`), non-blocking git drift check, deduplication, codebase verification, direct fixes for clear issues, dismissal explanations, one-by-one disputed triage, and `autodecide` (both at launch and switched mid-review).
- Implement `/herdr-review:delegate` (skill + CLI + prompt templates) supporting:
  - launching 1 interactive agent tab with design, plan, caller-summarized session context, and optional extra instructions,
  - explicit execution mode (`subagent` → `superpowers:subagent-driven-development`, `native` → `superpowers:executing-plans`),
  - strict fail-fast behavior if the required `superpowers` skill (or subagent dispatch capability in `subagent` mode) is unavailable in the target harness,
  - stopping cleanly after plan completion and test verification, before `finishing-a-development-branch`, with a herdr notification and mechanical commit listing,
  - immediate return (fire-and-forget) in the calling session after verifying the delegated agent started working.
- Keep full multi-host skill compatibility (Claude Code, Antigravity CLI `agy`, Grok, Codex, OpenCode), including `agy plugin validate --strict`.

### Non-Goals
- Adding a new config file format or breaking changes to `~/.config/herdr-review/config.yaml`.
- Running `/herdr-review:design-review` through a separate orchestrator tab (the calling session itself owns the brainstorming context and documents).
- Delegating execution without `superpowers` (explicitly refused with an error).
- Automatically committing design/plan edits made during `design-review`.
- Multi-agent parallel execution in `delegate` (delegation targets one profile/tab).

### Anti-Goals (Failure Conditions Even If Technically Working)
- **Silent fallback when `superpowers` is missing in `delegate`:** If the target harness lacks the required `superpowers` skill (or lacks subagent tooling when `mode=subagent`), the delegated agent must NOT improvise manual execution or silently switch to inline execution; it must stop immediately without modifying repo files, record failure, notify, and print an explicit error.
- **Auto-closing or accidentally closing a delegated tab:** Even when `settings.close_agents_on_finish: true`, `delegate` must NEVER auto-close the delegated tab because the user may continue working directly in that session. Generic `herdr-review close` / `herdr-review close latest` must never resolve to or close a `delegate` run.
- **Premature branch finishing in `delegate`:** The delegated agent must NOT merge, push, open a PR, delete a branch/worktree, or `git rm docs/superpowers/`.
- **Weakening dialog/permission safety:** Neither `design-review` nor `delegate` may ever auto-answer Claude Code's MCP approval dialog, Claude Code's `--add-dir` trust dialog, or `agy`'s folder trust dialog, nor select `Always allow` in OpenCode or `agy`, nor trust `$HOME` or `/`.
- **Shell expansion of arbitrary Markdown:** Long drafts, context summaries, or instructions containing backticks, `$`, quotes, or newlines must NEVER be passed through shell arguments where command substitution could execute or corrupt content.
- **Regressing `/herdr-review:review` or `/herdr-review:auto-decide`:** All existing unit and bats behavior for code review must remain intact; `latest` must remain review-only so existing «Как там ревью?» / «Закрой вкладки ревью» commands never target a `design-review` or `delegate` run.

## 3. Constraints

- **Runtime:** Python ≥ 3.11 + PyYAML only (no new third-party dependencies); herdr ≥ 0.9.0 (`HERDR_ENV=1`).
- **Config compatibility:** Reuse existing `profiles`, `presets`, and `settings` in `~/.config/herdr-review/config.yaml` with no required schema additions and no new reserved profile names beyond `orch` and `fixer`.
- **Antigravity (`agy`) plugin rules:**
  - Every `skills/<name>/SKILL.md` body must stay strictly below `24_000` bytes (`AGY_SKILL_MAX_BYTES`).
  - `.antigravity-plugin/plugin.json` has at most 3 `suggestedPrompts`, keeps three-way version/metadata parity with `.claude-plugin/plugin.json` and `herdr_review/__init__.py`, and passes `agy plugin validate --strict`.
  - All skills use `realpath "<skill_dir>/../../bin/herdr-review"` for runner discovery (supporting symlinked skill directories), pass `BypassSandbox: true` when available from the very first check/resolution call, and avoid `$(...)`, backticks, `$HR`, and shell redirections (`<`, `>`) in fenced `bash` blocks so `agy` prefix permission rules match.
- **Multi-host interactive prompts:** Skills use `AskUserQuestion` (Claude Code), `ask_user_question` (Grok), `ask_question` (Antigravity), or plain text on hosts without a question tool, paginating 4 options per page only on hosts with a 4-option cap, and skipping profile pickers when only 1 profile exists.
- **Read-only guarantee for `design-review`:** Reviewers must not modify, move, delete, or create files inside the repository; scratch artifacts stay inside `<run_dir>/scratch/<profile>/` and are removed on `finish`. In git workspaces, `tree_hash_before` / `_check_drift()` mechanically checks this guarantee even for yolo profiles.

## 4. Approaches Considered

*(Pure-skill direct `herdr` calls without Python CLI support were rejected up front: they lose `config.yaml` profiles, secret masking, harness session configs, dialog refusals, Codex update recovery, and exceed the 24 KB skill budget.)*

1. **Unified `Runner` with `run_kind` branches + extracted startup helper:** Extract startup helpers from `launch.py` and parameterize the existing 1549-line `Runner` in place on `run_kind`. Lowest initial diff, but grows an already-large monolithic `runner.py` with cross-workflow conditionals.
2. **Independent `design_review.py` and `delegate.py` modules over low-level primitives:** Leave `launch.py` and `runner.py` untouched and implement separate wait/collect/close loops using `herdr.py`/`kinds.py`/`agy.py`/`dialogs.py`. Zero risk to `review`, but duplicates complex harness-monitoring logic (Codex update recovery, `agy` sensor confirmation/busy grace, Grok background status, safe `close`), causing drift whenever a harness updates.
3. **Refactor shared lifecycle into `session.py` + `AgentPool` (`pool.py`), with three thin workflow facades (Chosen):** Extract run setup/preflight into `session.py` and universal agent-pool lifecycle (placement, startup, dialog handling, Codex startup-update recovery, observation, background tracking, waiting, prompting, failing, notifying, safe closing) into `pool.py`. Implement `review` (`launch.py` + `runner.py`), `design-review` (`design_review.py`), and `delegate` (`delegate.py`) as focused subclasses/facades over the same core.

**Why Approach 3 was chosen:** The user prioritized clean long-term architecture over minimal initial diff ("я бы пошёл по пути 3, я никуда не тороплюсь"). Using inheritance (`class Runner(AgentPool)`) eliminates duplication without breaking the existing white-box test suite's method/attribute patches, while keeping each workflow cleanly separated.

## 5. Architecture and Module Design

### 5.1 Module Map

```
herdr_review/
  config.py         # Unchanged schema & validation
  herdr.py          # Unchanged herdr CLI client
  dialogs.py        # Unchanged dialog recognition & startup resolution
  exclusive.py      # Unchanged machine-wide build queue
  gitutil.py        # Extended: try_repo_root(cwd) distinguishing "not a git repo" from real git errors
  render.py         # Unchanged template renderer
  sensor.py         # Unchanged agy status-line sensor
  kinds.py          # Extended: interactive=True mode for opencode
  agy.py            # Extended: delegate_rules() and extra_allow in prepare() (merges whenever orchestrator or extra_allow)
  layout.py         # Unchanged (code-review grid layout only; design-review always uses tabs)
  status.py         # Extended: per-kind phase sets (adding "delegated", "failed") via RunKindSpec
  session.py        # NEW: RunKindSpec registry, preflight, workspace resolution (strict non-git + unsafe-root guard),
                    #      run dir, profile/harness prep, role-named staging, secrets/logging,
                    #      atomic latest / latest-<kind> symlinks, single-tab startup (with Codex update guard)
  pool.py           # NEW: AgentPool base class — tab/pane placement, labeling by derived tab_prefix,
                    #      agent start, Codex update recovery, agy/grok/queue observation, read-only live view,
                    #      wait (with optional --checkin), prompt, fail, notify, parameterized collect,
                    #      safe close (respecting per-kind closable_phases), scratch cleanup
  scope.py          # Code-review scope helpers + kind_rules() extended with "delegate" role (agy + codex)
  launch.py         # Thin code-review launcher facade over session.py (re-exports legacy helpers)
  runner.py         # class Runner(AgentPool) — thin code-review facade (preserves all legacy symbols & patch seams)
  design_review.py  # NEW: DesignReviewOptions, prepare_design_review(), DesignReviewWorkflow(AgentPool)
  delegate.py       # NEW: DelegateOptions, launch_delegate(), DelegateWorkflow(AgentPool)
  cli.py            # Extended: `design-review`, `delegate`, kind-aware `run`/`status`/`close`
```

### 5.2 Single Source of Truth: `RunKindSpec`, Prefixes, Phases, and `latest` Symlinks

`run.json` stores `"run_kind"` (`"review"`, `"design-review"`, or `"delegate"`; missing defaults to `"review"` for pre-upgrade runs). Every per-kind property is derived from one `RunKindSpec` registry in `session.py` rather than stored redundantly:

| `run_kind` | `id_prefix` | `tab_prefix` | `latest` symlink | Allowed `phases` | `closable_phases` | `interactive_opencode` | `auto_close_allowed` |
|---|---|---|---|---|---|---|---|
| `"review"` | `hr` | `rv` | `latest` | `starting`, `reviewing`, `aggregating`, `fixing`, `disputed`, `finished`, `aborted` | `finished`, `aborted` | `False` | `True` |
| `"design-review"` | `dr` | `dr` | `latest-design-review` | `starting`, `reviewing`, `aggregating`, `disputed`, `finished`, `aborted` | `finished`, `aborted` | `False` | `True` |
| `"delegate"` | `dl` | `dl` | `latest-delegate` | `starting`, `delegated`, `finished`, `failed`, `aborted` | `finished`, `failed`, `aborted` | `True` | `False` (**Never**) |

- **Backward-compatible `latest` contract:**
  - `latest` continues to point **only** to `review` runs. `skills/review/SKILL.md` («Как там ревью?», «Закрой вкладки ревью»), `launch` hints, README, and SMOKE remain 100% intact.
  - `design-review` updates `latest-design-review`; `delegate` updates `latest-delegate`.
  - Symlinks are always updated **atomically** (create temporary symlink `<name>.<pid>.tmp`, then `os.replace()`) and only **after** the run succeeds its launch step (`launch` after orchestrator starts; `design-review` after run dir & prompts are written; `delegate` after delegated agent starts working).
- **`--kind` resolution in `status` and `close`:**
  - `status` and `close` accept `--kind review|design-review|delegate`.
  - Without `--kind` and without an explicit run path: checks `HERDR_REVIEW_RUN`, else resolves `latest` (i.e. latest `review` run).
  - With `--kind <k>`: ignores `HERDR_REVIEW_RUN` unless that run's `run_kind == k`, otherwise resolves `latest` (for `review`) or `latest-<k>` (for `design-review` / `delegate`).
  - **Safety guard on `close`:** `close` refuses to close a `delegate` run unless explicitly targeted (either by an explicit `<run_dir>` path OR `--kind delegate`), even when its phase is `finished` — preventing an accidental bare `herdr-review close` from terminating a session the user is still working in.
  - `/herdr-review:auto-decide` calls `"<runner>" status --kind review --json`.
- **Per-kind phase validation:** `RunStatus.set_phase()` / `Runner.phase()` validate against `RunKindSpec.phases` for that run's `run_kind`, so `review` runs cannot enter `delegated` or `failed`. `close()` uses `RunKindSpec.closable_phases` at both the initial guard and the post-close `--force` abort check so closing a `failed` delegate run never rewrites its phase to `aborted`.
- **Workspace resolution (`gitutil.try_repo_root` + `session.resolve_workspace`):**
  - `gitutil.try_repo_root(cwd)` runs `git -C <cwd> rev-parse --show-toplevel` with `LC_ALL=C`: returns `Path` on exit 0, returns `None` **only** when git exits non-zero with `"not a git repository"` in stderr, and raises `GitError` on any other failure (dubious ownership / `safe.directory`, corrupt `.git`, timeout).
  - `review` requires a git repository (`require_git=True`).
  - `design-review`, `delegate`, `status`, and `close` use `require_git=False`: try `try_repo_root(cwd)`, fall back to `cwd.resolve()` only when genuinely outside git.
  - **Unsafe non-git root refusal:** When `is_git=False`, `design-review` and `delegate` refuse `/` and `$HOME` (and `/tmp`, `/var`, `/etc`, `/usr`) so startup trust-dialog auto-answering can never permanently mark `$HOME` or `/` trusted in Claude Code, Codex, or Grok.
  - Outside git, runs are keyed by exact `cwd.resolve()`, so `status` and `close` without `--run <dir>` must be run from that same directory (documented in CLI/README).
  - `run.json` keeps `"repo": str(workdir)` (for compatibility with `recorded_repo()` and `status.json`) and records `"is_git": bool`.
- **Unfinished-run warnings:** `_unfinished_runs()` checks each run's `run_kind` and its `closable_phases`, wording warnings per kind (e.g., `another code review is not finished: ...`, `another design-review is not finished: ...`, `a delegation is still running: ...`).

### 5.3 Shared `session.py` Responsibilities

- `RUN_KINDS: dict[str, RunKindSpec]` and `spec_for(run_kind_or_meta) -> RunKindSpec`.
- `check_herdr_env(herdr, environ, runner_path)`: validates `HERDR_ENV == "1"`, `HERDR_WORKSPACE_ID`, `herdr.status_ok()`, and `runner_path.is_file()`.
- `resolve_workspace(cwd, *, require_git: bool, allow_unsafe_root: bool = False) -> tuple[Path, bool]`.
- `new_run_id(prefix: str = "hr", rng=None) -> str`.
- `basename_slug(root: Path) -> str` and `project_slug(root: Path) -> str` (re-exported from `launch.py`).
- **Role-named file staging:** `stage_doc(path: Path, role_name: str, workdir: Path, run_dir: Path) -> tuple[Path, bool]`: if `path.resolve()` is inside `workdir.resolve()`, returns `(path.resolve(), False)`; otherwise copies to `run_dir / "docs" / f"{role_name}{path.suffix or '.md'}"` (`docs/design.md`, `docs/plan.md`, `docs/context.md`, `docs/draft.md`, `docs/instructions.md`) and returns `(copy_path, True)`. Eliminates filename collisions completely.
- `stage_text(text: str, run_dir: Path, rel_path: str) -> Path`: writes short text into `run_dir` with mode `0o600` (inside `0o700` `run_dir`).
- `prepare_agents(...)`: validates executables in PATH, validates `agy` `--settings`, computes `startup_args` (including `agy.prepare(...)`), writes `opencode.json` if needed (using `RunKindSpec.interactive_opencode`), collects secret values for `Herdr.mask_values`, builds base environment and `LAUNCH_ENV_PREFIX` propagation, and logs omitted `--add-dir` flags.
- `start_single_tab_agent(...)`: shared synchronous launcher for a single top-level tab (`review`'s orchestrator and `delegate`'s worker):
  - Creates tab, starts agent, runs `mcp_check` / `resolve_startup_dialog` (never answering Claude MCP, Claude `--add-dir`, or `agy` trust).
  - **Codex startup-update guard:** inspects `outcome.codex_update` and `outcome.codex_updating` — never sends a prompt into a Codex update picker or running installer! Fails cleanly with an explicit message ("Codex shows a startup update screen / is updating in tab `<tab_id>`; finish or wait for the update, close with `herdr-review close <run_dir>`, and launch again") leaving the tab open for inspection.
  - Guards `agy` against prompting into a confirmation dialog (`_refuse_into_dialog`), submits terminal prompt with one stall retry, and on failure marks `status.json` `"aborted"` with `abort_reason`, leaves `latest*` untouched, leaves the tab open, and prints `Run directory: <run_dir>`.
- `atomic_symlink(link_path: Path, target: str)`.

### 5.4 Shared `AgentPool` (`pool.py`) and White-Box Test Compatibility

To preserve 100% compatibility with the existing white-box test suite (`test_runner_*.py`, `test_cli.py`), workflows **inherit** from `AgentPool`:

- `class Runner(AgentPool)` in `herdr_review/runner.py` (code review)
- `class DesignReviewWorkflow(AgentPool)` in `herdr_review/design_review.py`
- `class DelegateWorkflow(AgentPool)` in `herdr_review/delegate.py`

**Test-seam guarantees:**
- `AgentPool._call_load_config(environ)` is overridden by `Runner` to call `herdr_review.runner.load_config(environ=environ)`, so every existing `mock.patch("herdr_review.runner.load_config")` test continues working untouched.
- `self.status`, `_observe`, `_summary`, `_set_state`, `_close_codex_startup`, `_reload`, and all exported constants (`DRIFT_GONE`, `DRIFT_NOTHING_NEW_OR_GONE`, `BUSY_GRACE_SEC`, `SCREEN_BUSY_LIMIT_SEC`, `check_review_file`, `retry_text`, `RunnerError`) remain directly accessible on `Runner` / `herdr_review.runner`.
- `cli.py` instantiates `Runner(run_dir)` directly when `run_kind == "review"` or `run.json` cannot be read (so `mock.patch("herdr_review.cli.Runner")` in `test_cli.py` continues passing untouched), dispatching to `DesignReviewWorkflow` or `DelegateWorkflow` only when `run.json` specifies `"design-review"` or `"delegate"`.
- `design-review` agents use `role: "reviewer"` (NOT a separate `design-reviewer` role), so every Codex startup-update guard and locked merge in `status.py` and `pool.py` applies automatically without duplicating role checks.

**Core `AgentPool` capabilities:**
- **Tab / pane placement:** `place_tabs(specs, role, label_of, result_file_of)` with automatic rollback on creation failure; `place_grid(specs, role, root_tab, root_pane, result_file_of)` for `review`.
- **Labeling & ownership:** `_label`, `_relabel`, `_check_tab` all derive `tab_prefix` from `spec_for(self.run).tab_prefix` (`rv`, `dr`, `dl`).
- **Agent lifecycle:** `start_agent`, `send_prompt`, `prompt`, `observe`, `fail`, `notify`, `stop_queue_holder`, `remove_scratch`.
- **Read-only live view:** `live_agent_view(name, environ) -> dict | None` — strictly **read-only** observation used by `cmd_status` for `delegate` runs: verifies exact herdr session match (`herdr_socket_path` / `herdr_session` recorded AND equal to caller's `environ`), queries `herdr.agent_get(name)` + `agy.read_state` / `grok_background` / `exclusive.live_wrappers`, and returns a display overlay **without writing `status.json`, without renaming tabs, and without stopping queue holders**.
- **Waiting:** `wait(agent=None, checkin_sec=None)` — supports optional `--checkin SEC` override on `herdr-review run wait` (defaulting to `run.json["checkin_sec"]`), letting an interactive caller shorten the check-in interval under hosts with short shell timeouts (e.g. OpenCode 2 min).
- **Parameterized validation & collection:** `template_filler_lines(template_name="reviewer.md")` and `check_review_file(path, template_name="reviewer.md")` accept the prompt template filename so `design-review` checks against `design-reviewer.md` placeholders rather than `reviewer.md`. `collect_reviewers(template_name=..., check_drift=...)` drives validation, single re-prompt on missing/invalid review, and optional git drift check.
- **Safe closing:** `close(force=False, environ=None)` checks herdr session, verifies `tab_prefix` ownership on every tab, uses `RunKindSpec.closable_phases`, reloads across concurrent rounds, closes caller's own tab last, stops queue holders, and removes `scratch/`.

### 5.5 Harness-Specific Adjustments (`kinds.py`, `agy.py`, `scope.py`)

- **`opencode` (`kinds.py`):**
  - `opencode_config(run_dir, *, interactive: bool = False)`:
    - `interactive=False` (`review`, `design-review`): unchanged — allows `<run_dir>/*`, denies `.env`/`.env.*` reads (keeping `.env.example`), denies `question`.
    - `interactive=True` (`delegate`): allows `<run_dir>/*` only; leaves `question` and `.env` rules at OpenCode's defaults so the user can interact normally.
  - `startup_env("opencode", run_dir, *, interactive: bool = False)`:
    - `interactive=False`: sets `OPENCODE_CONFIG` and `OPENCODE_DISABLE_PROJECT_CONFIG=1` (unchanged).
    - `interactive=True`: sets `OPENCODE_CONFIG` only — does NOT set `OPENCODE_DISABLE_PROJECT_CONFIG=1`, so project skills, root `AGENTS.md`, and repo config load normally.
- **`agy` (`agy.py` + `scope.py`):**
  - `agy.delegate_rules(runner)` returns allow rules for the runner calls a delegated `agy` agent makes on completion/error: `command("<runner> run finish")`, `command(<runner> run finish)`, `command("<runner> run fail")`, `command(<runner> run fail)`, `command("<runner> run notify")`, `command(<runner> run notify)` (never `exclusive`).
  - `agy.prepare(..., orchestrator: bool = False, extra_allow: Sequence[str] = ())` merges `permissions` whenever `orchestrator=True` **or** `extra_allow` is non-empty, preserving user and profile permission rules.
  - `scope.kind_rules("agy", "delegate", runner_path)` renders `prompts/agy-delegate.md` instructing a delegated `agy` agent to:
    1. Pass `BypassSandbox: true` for `"{RUNNER}" …`, `git add`, `git commit`, `herdr …`, and commands needing network/outside-sandbox access;
    2. Run `"{RUNNER}" …` commands as written (no `$()`, backticks, or redirections);
    3. Read `CLAUDE.md` and `.claude/rules/`;
    4. **Propagate to subagents:** in `subagent` mode (`superpowers:subagent-driven-development`), copy the `BypassSandbox` (for `git add`, `git commit`, tests needing network/outside-sandbox) and `CLAUDE.md`/`.claude/rules/` rules into **every** implementer/reviewer subagent prompt, because `agy` subagents do not inherit the controller's handoff prompt and `superpowers`' `antigravity-tools.md` does not cover sandbox rules.
- **`codex` (`scope.py`):**
  - `scope.kind_rules("codex", "delegate", runner_path)` renders `prompts/codex-delegate.md` instructing a delegated `codex` agent to request escalation / run outside the Codex sandbox for `"{RUNNER}" run …` commands (since Codex's sandbox blocks the herdr socket), so `run finish` / `run fail` / `run notify` actually reach herdr.
- **`claude` (`kinds.py`):** Unchanged across all three workflows (`review`, `design-review`, `delegate`): session-only `--settings` grants `enableAllProjectMcpServers: true`, `attribution.commit: ""`, and `permissions.additionalDirectories: [<runs_dir>]`, and strips redundant `--add-dir` for `<runs_dir>` (unless the profile passes its own `--settings`).

### 5.6 Shared Prompt Fragment & Caller Prompt (`prompts/supervise-reviewers.md`)

To keep `skills/design-review/SKILL.md` far below the 24,000-byte Antigravity limit **and** eliminate safety-rule drift between code review and design review:

- Extract the reviewer-supervision rules from `prompts/orchestrator.md` (Phase 1 statuses, Codex startup-update recovery/deadline/lock rules, Phase 2 wait/collect loop, and every harness dialog rule — Claude MCP, Claude `--add-dir`, trust dialogs, OpenCode `Allow once`/`esc`, `agy` dialogs/trust, Grok background/queue, stuck-agent recovery, read-only repository protection including `git worktree add` refusal) into a single shared fragment `prompts/supervise-reviewers.md`.
- Render `prompts/supervise-reviewers.md` into:
  1. `prompts/orchestrator.md` (existing code-review orchestrator, with fixer-specific clauses kept in `orchestrator.md`), and
  2. `prompts/design-caller.md` → written per run to `<run_dir>/caller.md` with exact `RUN_DIR`, `RUNNER`, `RUN_ID`, `REVIEWERS`, `DOCS`, `AUTODECIDE`, `CHECKIN_SEC`, per-host caller waiting rules (Claude Code / OpenCode longer shell timeout, `agy` background wakeup without timers or parallel runner calls, Codex socket escalation), and triage/disputed/report instructions.
- `test_prompts.py` verifies both `orchestrator.md` and `design-caller.md` render the exact same supervision fragment with zero safety-rule drift.

## 6. Feature 1: `/herdr-review:design-review`

### 6.1 CLI Interface (Two-Step Launch)

```bash
# Step 1 — prepare run directory, stage docs, render prompts + caller.md (returns fast, <1s)
herdr-review design-review \
  [--preset NAME | --reviewers p1,p2] \
  [--design PATH] \
  [--plan PATH] \
  [--draft-file PATH] \
  [--context-file PATH] \
  [--notes TEXT | --notes-file PATH] \
  [--autodecide | --no-autodecide] \
  [--json]

# Step 2 — place and start all reviewers (reuses existing `run start-reviewers`)
herdr-review run start-reviewers --run "<run_dir>"
```

**Why two-step (matching `launch` → `run start-reviewers`):** Starting N reviewers sequentially can exceed a host's default shell timeout (2 min in Claude Code / OpenCode). Separating preparation from startup guarantees the caller receives `run_dir` and `<run_dir>/caller.md` before any tab is opened; if `start-reviewers` fails placement or times out, tabs roll back or can be inspected/closed cleanly via `run_dir`.

**Validation rules:**
- Reviewers resolved from `--reviewers`, else `--preset`, else `presets.default.reviewers` (error if none, duplicate profiles, unknown profile, or zero usable executables in PATH; missing executables among multiple reviewers skipped with a warning).
- At least one review target must be provided (`--design`, `--plan`, or `--draft-file`).
- `--notes` and `--notes-file` are mutually exclusive. Long or Markdown text (drafts, context summaries, multi-line notes, anything containing quotes/backticks/`$`) is **always** passed via file (`--draft-file`, `--context-file`, `--notes-file`), never through shell arguments.
- Every provided file path (`--design`, `--plan`, `--draft-file`, `--context-file`, `--notes-file`) must exist and be a regular file (resolved relative to `cwd` after `expanduser()`).
- In non-git workspaces, refuses `/` and `$HOME` (and system roots).

**Preparation output:**
- Creates `<runs_dir>/<project_slug>/<timestamp>-<run_id>` (`run_id = drXXXX`), stages external files into `<run_dir>/docs/<role><ext>`, renders `prompts/design-reviewer.md` per reviewer into `<run_dir>/prompts/<profile>.md`, renders `prompts/design-caller.md` into `<run_dir>/caller.md`, writes `run.json` (`run_kind: "design-review"`, `is_git`, `reviewers`, `docs`, `autodecide`, `layout: "tabs"`, `checkin_sec`, `close_agents_on_finish`, `herdr_session`, `herdr_socket_path`, `workspace_id`, `runner`) and `status.json`, atomically updates `latest-design-review`. `design-review` always opens one herdr tab per reviewer (`layout: "tabs"`), ignoring `settings.layout` from `config.yaml`.
- Prints summary (or `--json` payload including `run_id`, `run_dir`, `caller_prompt`, `reviewers`, `skipped`, `docs`, `autodecide`, `warnings`, `hints`).

### 6.2 `DesignReviewWorkflow` (`run …` Subcommands)

`cmd_run` inspects `run.json["run_kind"]` and dispatches to `DesignReviewWorkflow` for `"design-review"`:
- `run start-reviewers` → records `tree_hash_before` (when `is_git=True`), places and starts all reviewers via `AgentPool` (with `role: "reviewer"`), sets phase `"reviewing"`, returns `agents` summary. On placement failure, rolls back created tabs and marks phase `"aborted"` with `Run directory: <run_dir>`.
- `run wait [--agent NAME] [--checkin SEC]` → delegates to `AgentPool.wait()`.
- `run collect` → delegates to `AgentPool.collect_reviewers(template_name="design-reviewer.md", check_drift=is_git)` — validates review files against `design-reviewer.md`, re-prompts once on invalid/missing review, runs non-blocking git drift check when `is_git=True` (omitted when `is_git=False`).
- `run reviews` (new helper subcommand) → prints JSON mapping each collected reviewer profile to `{path, content}` (and `run caller` prints `<run_dir>/caller.md` text) so calling sessions running in strict sandboxes (like `agy` or Claude Code auto mode) can read `caller.md` and `reviews/*.md` through the runner CLI without out-of-workspace file permission prompts.
- `run prompt NAME [--file PATH] [--retry]` → delegates to `AgentPool.prompt()`.
- `run fail NAME --reason TEXT` → delegates to `AgentPool.fail()`.
- `run autodecide` → flips `autodecide: true` and `autodecide_switched_at` in `status.json` (one-way, idempotent).
- `run notify --title … [--body …] [--sound …]` → delegates to `AgentPool.notify()`.
- `run phase NAME` → validates against `design-review` phases (`reviewing`, `aggregating`, `disputed`).
- `run finish` → marks `phase: "finished"`, clears `waiting_for_user`, sends herdr notification (`herdr-review: дизайн-ревью готово`, body `<run_id>: отзывов <N>`), stops any build-queue holder, closes reviewer tabs ONLY if `close_agents_on_finish` is true, and removes `scratch/`. (Does NOT touch git commits.)
- `start-fixer` returns a clear `RunnerError` on a `design-review` run.

### 6.3 Reviewer Prompt (`prompts/design-reviewer.md`) & Validation

- **Context block:** workspace directory, git/non-git note, reviewer profile, design doc / draft reference, plan doc reference (or `(not provided)`), session context reference (or `(not provided)`), reviewer notes / focus (or `(not provided)`).
- **Hard rules:** strictly read-only on the workspace (same repository protection, scratch-dir rule, no questions, write to `{RESULT_PATH}` and reply `DONE`). Reviewers read referenced design/plan files directly from disk (committed or uncommitted). When `is_git=True`, includes the `git clone` scratch rule and forbids `git worktree add`; when `is_git=False`, renders a non-git read-only variant (no `git clone`/`git diff` commands; scratch experiments under `{SCRATCH_DIR}`). Heavy commands go through `{EXCLUSIVE_RULES}`, plus `{KIND_RULES}` for `agy`.
- **Review focus:**
  1. **Codebase Reality:** check referenced files, symbols, signatures, configs, tests, and conventions against the actual repository; flag contradictions, missing hooks, and duplicated mechanisms.
  2. **Architecture & Failure Modes:** edge cases, concurrency/races, security/permissions, backward compatibility, operational failure modes, unnecessary complexity / YAGNI.
  3. **Completeness & Ambiguity:** underspecified interfaces, missing error handling, places a builder would have to guess incorrectly.
  4. **Plan Consistency (when a plan is provided):** every design requirement covered by tasks; valid task ordering and interface contracts; real file paths and verification commands; no hidden dependencies or untestable steps.
  5. **Respect Settled Decisions:** do not nitpick prose style or reopen explicit user requirements/constraints from the session context unless there is a concrete technical flaw.
- **Output format (strict, validated by `check_review_file(..., template_name="design-reviewer.md")`):**
  - `### Strengths`
  - `### Critical Issues` (required)
  - `### Important Issues` (required)
  - `### Minor Issues` (required)
  - `### Assessment` (required, with `**Ready to proceed:** [Yes / No / With fixes]` and `**Reasoning:** [...]`, checked against `design-reviewer.md` template filler lines).

### 6.4 Skill Behavior (`skills/design-review/SKILL.md` + `<run_dir>/caller.md`)

`skills/design-review/SKILL.md` stays compact (~6–8 KB, well below 24 KB):

1. **Preconditions & runner discovery:** Identical contract to `skills/review/SKILL.md` (`HERDR_ENV=1`, `realpath`, `BypassSandbox: true`, no `$()`/backticks/redirections).
2. **Read config:** `"<runner>" profiles --json`.
3. **Parse arguments:**
   - Bare profile names (`codex`, `codex,grok`) or `reviewers=a,b` or a preset name from `presets` (uses its `reviewers` list).
   - `autodecide` / `no-autodecide`.
   - Explicit file paths pointing to design/plan docs.
   - Any remaining text → notes (`--notes` only if short plain single-line text free of quotes/backticks/`$`, otherwise written via file tool and passed as `--notes-file`).
4. **Interactive questions (only when unspecified):**
   - If no reviewers/preset were named:
     1. Reviewers — multi-select over `profiles` (mark members of `presets.default.reviewers` with ★ if present; skip if only 1 profile exists).
     2. Autodecide — «да / нет» (default from `settings.autodecide`).
   - Target selection:
     - Auto-detect design and plan paths from the current session context (or args).
     - If both design and plan exist and the user didn't specify which, ask one single-choice question: «Только дизайн» / «Дизайн и план» / «Только план».
     - If neither file exists yet (early brainstorming): write the current design draft via the host's file-write tool into a scratch/temp file outside the repository (e.g. conversation scratch dir on `agy`, `/tmp/…` elsewhere) and pass `--draft-file` — never dirtying the repository and never passing Markdown via shell args.
     - Capture important settled decisions/constraints not yet in the doc into a context file (`--context-file`).
5. **Prepare and follow `<run_dir>/caller.md`:**
   - Run `"<runner>" design-review … --json`. If warnings mention an unfinished earlier design-review, note it to the user.
   - Read the generated run instructions via `"<runner>" run caller --run "<run_dir>"` (or reading `<run_dir>/caller.md`) and follow them to completion:
     - Start reviewers via `"<runner>" run start-reviewers --run "<run_dir>"`.
     - Loop `run wait` / `run collect` using the shared supervision rules from `prompts/supervise-reviewers.md` + per-host waiting mechanics (`agy` background wakeup without timers, longer shell timeout on Claude/OpenCode, Codex escalation).
     - Fetch collected reviews via `"<runner>" run reviews --run "<run_dir>"` (no out-of-workspace read prompts).
     - Report any unexpected git drift from `run collect` clearly (non-blocking).
     - Deduplicate, verify against the real codebase and session context, classify into AUTO / DISMISSED / DISPUTED:
       - **AUTO** → edit the **original** design/plan file(s) directly (never a staged copy, never auto-commit), or update in-chat draft/agreements if reviewing an unwritten draft.
       - **DISMISSED** → drop with a concrete 1-line Russian justification.
       - **DISPUTED** → handle **one at a time** (problem, analysis, variants with pros/cons, one clear recommendation + why), with `run notify --sound request` when `autodecide` is off; accept variant letter, custom answer, «не исправлять», «стоп», or «авто» / «дальше сам» (or `/herdr-review:auto-decide` invoked in this session) to call `run autodecide --run "<run_dir>"` and resolve the rest with «Проверка решения» + «под вопросом».
     - Finish via `"<runner>" run finish --run "<run_dir>"` (and write `<run_dir>/report.md` if accessible or pass `--report-file` from scratch; report summary printed in chat).
6. **Later:** «Как там дизайн-ревью?» → `"<runner>" status --kind design-review`; «Закрой вкладки дизайн-ревью» → `"<runner>" close --kind design-review`.

## 7. Feature 2: `/herdr-review:delegate`

### 7.1 CLI Interface

```bash
herdr-review delegate \
  --profile NAME \
  --mode subagent|native \
  --plan PATH \
  [--design PATH] \
  [--context-file PATH] \
  [--instructions TEXT | --instructions-file PATH] \
  [--focus] \
  [--json]
```

**Validation rules:**
- `--profile` must exist in `config.yaml` and its executable (`kind`) must be in PATH; if `kind == "agy"`, its profile `--settings` is validated upfront.
- `--mode` is required and must be `"subagent"` or `"native"`.
- `--plan` is required and must point to an existing file.
- `--design`, `--context-file`, and `--instructions-file` must point to existing files when provided; `--instructions` and `--instructions-file` are mutually exclusive. Multi-line or Markdown text always goes via `--context-file` / `--instructions-file`.
- In non-git workspaces, refuses `/` and `$HOME` (and system roots).

**Execution & output:**
- `launch_delegate()` creates `<runs_dir>/<project_slug>/<timestamp>-<run_id>` (`run_id = dlXXXX`), stages external `--design` / `--plan` / `--context-file` / `--instructions-file` into `<run_dir>/docs/<role><ext>`, prepares interactive-friendly harness config (`opencode` interactive mode; `agy` session settings with `delegate_rules(runner_path)`), records `branch` and `head` when `is_git=True`, renders `prompts/delegate.md` to `<run_dir>/handoff.md`, writes `run.json` (`run_kind: "delegate"`, `is_git`, `branch`, `head`, `mode`, `skill`, `worker`, `docs`, `herdr_session`, `herdr_socket_path`, `workspace_id`, `runner`) and `status.json`.
- Creates 1 tab `dl-<run_id>: <profile>` in `workdir` (current branch/worktree) with a **clean interactive environment**: only `startup_env(kind, run_dir, interactive=True)`, the profile's own `env`, and config-path overrides (`HERDR_REVIEW_CONFIG` / `XDG_CONFIG_HOME` when set at launch) — **never** `HERDR_REVIEW_RUN`, `HERDR_REVIEW_AGENT`, or `GIT_OPTIONAL_LOCKS=0`, so the tab remains an ordinary session after plan completion (and `herdr-review status` / `close` / `exclusive` typed later in that tab behave normally). The delegated agent does not wrap builds/tests in `herdr-review exclusive` and passes `--run "<run_dir>"` explicitly to its `run finish` / `run fail` / `run notify` commands.
- Starts the agent via `session.start_single_tab_agent()` (resolving trust dialogs, refusing Claude MCP / Claude `--add-dir` / `agy` trust, guarding against Codex startup update picker/installer and `agy` confirmation dialogs), sends `Read <run_dir>/handoff.md and follow it exactly.`, verifies the agent started working, sets phase `"delegated"` and agent state `"working"`, atomically updates `latest-delegate` (NEVER `latest`!), focuses the tab only if `--focus`, prints summary (run dir, agent name, tab, profile, mode, skill, focus / `status --kind delegate` / `close --kind delegate` hints), and exits 0.
- On startup failure after tab creation: marks `status.json` `"aborted"` with `abort_reason`, leaves `latest-delegate` untouched, leaves the tab open for inspection, and prints `Run directory: <run_dir>`.

### 7.2 `DelegateWorkflow` (`run …`, `status`, `close`)

- `run finish`: accepted from `"delegated"` **or** `"aborted"` (covers manual prompt recovery after a launch stall!). Computes commits made during delegation via `_log_commits()` when `is_git=True`, records `commits`, sets `phase: "finished"`, sets agent state `"done"`, clears `waiting_for_user`, relabels tab `dl-<id>: <profile> ✓`, sends herdr notification (`herdr-review: план выполнен`, body `<run_id> (<profile>): готово, коммитов <N>`, `sound="done"`). **Never closes the tab**, regardless of `settings.close_agents_on_finish`.
- `run fail NAME --reason TEXT`: accepted from `"delegated"` or `"aborted"`. Marks agent `"failed"` with reason, relabels tab `dl-<id>: <profile> ✗`, sets `phase: "failed"`, clears `waiting_for_user`, and **sends the failure herdr notification itself** (`herdr-review: ошибка делегирования`, body `<run_id> (<profile>): <reason>`, `sound="done"`) without flipping `waiting_for_user` or overwriting the ` ✗` label.
- `run notify --title … [--body …] [--sound …]`: sends herdr notification; on `sound == "request"` sets `waiting_for_user: true` and relabels tab `dl-<id>: <profile> ❓` (for mid-execution questions to the user).
- `status`: **strictly read-only**. When called on a `delegate` run in `"delegated"` phase from the verified same herdr session, overlays `live_agent_view()` (live `working` / `blocked` / `idle` / `done` / `gone` state) onto the output without writing `status.json`, without renaming tabs, and without stopping queue holders. Prints delegate-specific text (`run <id> (delegate: <mode>)  phase: <phase>  workdir: <repo>`, branch if git, commits if recorded, «ожидает ответа пользователя во вкладке делегата»).
- `close`: checks herdr session and `dl-<id>:` tab label ownership. Refuses unless explicitly targeted by `<run_dir>` path or `--kind delegate`. While `phase == "delegated"`: if the tab is still alive, refuses unless `--force`; if `herdr.tab_get` reports `tab_not_found` (tab already closed / crashed), marks `aborted` cleanly without requiring `--force`. Once `phase` is `"finished"`, `"failed"`, or `"aborted"`, closes cleanly without modifying `failed`/`finished` phase.
- Unsupported `run` subcommands (`start-reviewers`, `start-fixer`, `collect`, `autodecide`) raise a clear `RunnerError`.

### 7.3 Handoff Prompt (`prompts/delegate.md`)

1. **Mandatory Precondition — `superpowers` Availability Gate (FIRST action before any repo edit):**
   - Names the required mode and skill:
     - `subagent` → `superpowers:subagent-driven-development` (or un-namespaced `subagent-driven-development` on hosts that do not namespace plugin skills, such as Codex / OpenCode), **and** a live subagent dispatch tool in this harness.
     - `native` → `superpowers:executing-plans` (or un-namespaced `executing-plans`).
   - Instructs the agent to verify via its host's own skill catalog / skill tool that the required skill is installed (and in `subagent` mode that subagent dispatch is available; never silently degrade `subagent` to inline `executing-plans`).
   - **If unavailable:**
     - Do NOT implement any part of the plan. Do NOT edit or create repository files. Do NOT fall back to manual execution.
     - Run `"{RUNNER}" run fail {AGENT_NAME} --reason "superpowers unavailable: {SKILL_NAME}" --run "{RUN_DIR}"` (which marks `failed`, labels the tab ` ✗`, and fires the herdr error notification).
     - Print a clear error message in Russian explaining that execution was aborted because `{SKILL_NAME}` is not available in this harness, and end the turn immediately.
2. **Workspace & Superpowers Startup Declaration:**
   - Declares explicitly: work directly in `{WORKDIR}` (on branch `{BRANCH}` when in git) — this is already the isolated workspace for this plan. Do **not** invoke `superpowers:using-git-worktrees` to create a new worktree or branch, and do not pause to ask whether to set up a worktree.
3. **Documents and Context (Preserving SDD Ledger Identity):**
   - **Canonical Plan Path:** `{PLAN_CANONICAL}` (always the original path — repo-relative when in-repo, absolute when outside — so the SDD workspace/ledger key matches if the user later returns to the originating session!). If the plan lived outside `{WORKDIR}`, also notes `{PLAN_STAGED}` strictly as a read fallback when sandbox rules block reading the original path.
   - **Design Document:** `{DESIGN_REFERENCE}` (or `(not provided)`).
   - **Session Context:** `{CONTEXT_REFERENCE}` (or `(not provided)`).
   - **Additional Instructions:** `{INSTRUCTIONS_REFERENCE}` (or `(not provided)`).
4. **Execution Instructions:**
   - Read the design document, plan document, and session context in full.
   - Invoke the required `superpowers` skill immediately and execute the full plan continuously without pausing to ask whether to start or continue between tasks.
5. **Completion Boundary (Explicit Override):**
   - Complete every task, task review (in `subagent` mode), final whole-branch review, and full test suite verification.
   - **Stop BEFORE `superpowers:finishing-a-development-branch`:** do NOT merge, push, open a PR, delete the branch/worktree, or `git rm docs/superpowers/`.
   - Run `"{RUNNER}" run finish --run "{RUN_DIR}"`.
   - Print a concise Russian summary (implemented scope, commits created, verification results, any rulings or deferred minors) and wait for the user.
6. **Harness Rules (`{KIND_RULES}`):**
   - For `agy`: `prompts/agy-delegate.md` (including subagent rule propagation!).
   - For `codex`: `prompts/codex-delegate.md` (escalate/unsandbox `"{RUNNER}" run …` calls so they reach the herdr socket).

### 7.4 Skill Behavior (`skills/delegate/SKILL.md`)

1. **Preconditions & runner discovery:** Same contract as all other skills (`HERDR_ENV=1`, `realpath`, `BypassSandbox: true`, no shell wrappers).
2. **Read config:** `"<runner>" profiles --json`.
3. **Parse arguments:**
   - Profile name matching `profiles` (or `profile=<name>`).
   - Mode: `subagent` / `subagent-driven` / `sdd` → `subagent`; `native` / `inline` / `executing-plans` → `native` (or `mode=subagent|native`).
   - `focus` → passes `--focus`.
   - Explicit paths for design/plan.
   - Remaining free text → instructions (`--instructions` only if short plain single-line text free of quotes/backticks/`$`, else written via file tool and passed as `--instructions-file`).
4. **Interactive questions (only for missing required fields):**
   - If profile not provided → single-select over `profiles` (skip if only 1 profile exists, stating which one is used).
   - If mode not provided → single-select:
     - `subagent` (`superpowers:subagent-driven-development`)
     - `native` (`superpowers:executing-plans`)
   - **Default-branch guard:** If inside a git repository on the default branch (`master` / `main` / `origin/HEAD`), explicitly warn and ask confirmation before delegating implementation onto the default branch.
5. **Identify documents & summarize session context:**
   - Locate plan file (required) and design file (expected, optional if none exists) from session context or args. If plan file is unknown, ask the user for its path before proceeding.
   - Summarize relevant session context not captured in the docs (key rationale, rejected alternatives, edge cases, caveats) into a file written via the host's file-write tool outside the repository (e.g. conversation scratch dir on `agy`, `/tmp/…` elsewhere) and pass `--context-file`.
6. **Launch & finish turn:**
   - Run `"<runner>" delegate …`. Wait if backgrounded.
   - Exit 0 → display the printed summary (run dir, tab, agent name, mode, `herdr agent focus`, `status --kind delegate`, `close --kind delegate`, plus `run finish --run <dir>` note if the user finishes manually) and remind the user they can continue in the new tab or return here once finished; end turn immediately.
   - Exit 1 → print stderr verbatim + same safe failure handling as `skills/review/SKILL.md` (read visible screen on unknown dialog without pressing keys; never `herdr agent prompt` an `agy` agent).

## 8. Plugin Metadata, Documentation, and Testing

- **Manifests:**
  - Update `.claude-plugin/plugin.json`, `.antigravity-plugin/plugin.json`, and `herdr_review/__init__.py` description & version (bump to `0.9.0` at release time or keep consistent across all three).
  - Update `.antigravity-plugin/plugin.json` `suggestedPrompts` (capped at 3) to:
    `["/herdr-review:review default", "/herdr-review:design-review", "/herdr-review:delegate"]`.
- **Docs:**
  - Update `README.md` with installation symlinks (for Codex/OpenCode), usage sections for `design-review` and `delegate`, CLI reference (`--kind`, `--checkin`, `run reviews`, `run caller`), non-git directory rules, and troubleshooting notes.
  - Extend `tests/SMOKE.md` with real-herdr smoke checks for `/herdr-review:design-review` (parallel reviewers, draft mode, disputed triage, non-git workspace including Codex onboarding check) and `/herdr-review:delegate` (`subagent`/`native`, missing-`superpowers` error stop, post-finish tab preserved).
- **Tests:**
  - All existing unit tests (`tests/unit/test_*.py`) and bats tests (`tests/bats/*.bats`) must pass without losing coverage or breaking existing white-box patches.
  - New unit test modules:
    - `test_session.py` (`RunKindSpec`, strict `try_repo_root`, unsafe non-git root refusal, role-named staging, atomic `latest` / `latest-<kind>` symlinks, single-tab startup including Codex update refusal & dialog refusals)
    - `test_pool.py` (`AgentPool` placement, derived `tab_prefix` ownership checks, observation, read-only `live_agent_view`, `wait --checkin`, parameterized `check_review_file`, `close` with `closable_phases`)
    - `test_design_review.py` (CLI parsing & validation, two-step prepare → `run start-reviewers`, `run collect` with git drift + non-git skip, `run reviews`/`run caller`, `run autodecide`, `run finish`, `close_agents_on_finish`)
    - `test_delegate.py` (CLI parsing & validation, interactive `opencode` config, `agy` delegate allow rules + `permissions` merge, Codex delegate prompt rules, launch & prompt delivery, `run finish` from `delegated`/`aborted` with commits & never closing tab, `run fail` sending notification with `✗` label, read-only live `status` refresh without racing or writing, `close` explicit-target guard & already-gone tab handling)
  - Extend `test_prompts.py` (assert shared `supervise-reviewers.md` fragment parity across `orchestrator.md` and `design-caller.md`; assert `design-reviewer.md`, `delegate.md`, `agy-delegate.md`, `codex-delegate.md` placeholder sets & safety rules), `test_plugin.py` (4 skills, `agy plugin validate --strict`, `BypassSandbox` + `realpath` + `< 24 KB` + no shell wrappers across all 4 skills), `test_cli.py` (`--kind`, `HERDR_REVIEW_RUN` precedence with `--kind`, `latest` backward compat, per-kind `status` text, non-git `status`/`close`), and bats e2e tests with `fake-herdr`.

## 9. Decisions Made by User vs Left to Builder

### Explicitly Decided by User
- Two new skills in `herdr-review`: `design-review` and `delegate` (naming approved).
- `design-review` supports both files (design / plan / design+plan) and unwritten in-chat drafts, runs 1..N reviewers in parallel herdr tabs, returns results to the calling session, fixes clearly valid items, dismisses invalid items with explanations, handles disputed items one by one with options & recommendation, and supports `autodecide` (at launch or mid-flow).
- `delegate` transfers design, plan, context, and optional instructions to a new herdr tab, runs via `superpowers` with explicit mode choice (`subagent` vs `native`), stops with an error without executing if `superpowers` is unavailable, stops before branch finishing so the user can continue in either tab, and leaves the originating session free after launch.
- Architectural approach: Approach 3 (`AgentPool` core + three thin workflow facades), single branch (`feat/design-review-and-delegate`) via `git switch -c`.
- Resolved during design review:
  - `delegate` tab runs with a clean interactive environment (no `HERDR_REVIEW_RUN`, `HERDR_REVIEW_AGENT`, or `GIT_OPTIONAL_LOCKS=0`, and no `herdr-review exclusive` build-queue wrapping); runner commands pass `--run` explicitly.
  - `design-review` always uses one herdr tab per reviewer (`layout: "tabs"`), ignoring `settings.layout` from `config.yaml` (no peer-grid layout).
  - `claude` profiles keep the same session-only `--settings` (`enableAllProjectMcpServers: true`, `attribution.commit: ""`, `permissions.additionalDirectories: [<runs_dir>]`) across `review`, `design-review`, and `delegate`.

### Left to the Builder
- Exact internal helper names and private method signatures inside `session.py`, `pool.py`, `design_review.py`, and `delegate.py`, provided public CLI flags, `run.json`/`status.json` semantics, and backward compatibility with existing `Runner`/`launch` imports and test patches are preserved.
- Exact Russian/English wording of CLI human-readable output and prompts, provided every required rule, placeholder, heading, and safety constraint in Sections 5–7 is enforced and covered by tests.
- Exact bats scenario organization and test helper layout.
