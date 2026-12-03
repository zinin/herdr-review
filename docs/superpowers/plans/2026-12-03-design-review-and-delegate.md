# `AgentPool` Core, `/herdr-review:design-review`, and `/herdr-review:delegate` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Refactor `herdr-review`'s agent-lifecycle machinery into a shared `session.py` + `AgentPool` (`pool.py`) core and build two new workflows on top of it — `/herdr-review:design-review` (parallel read-only design/plan review returning to the calling session) and `/herdr-review:delegate` (delegating full `superpowers` execution in `subagent` or `native` mode to another harness tab).

**Architecture:** Extract run setup, preflight, workspace resolution, staging, atomic symlinks, and single-tab agent startup into `herdr_review/session.py`, and extract generic agent-pool supervision (`place_tabs`, `start_agent`, Codex update recovery, `agy`/`grok`/queue observation, `wait`, `collect`, `prompt`, `fail`, `notify`, `close`) into `herdr_review/pool.py` as base class `AgentPool`. Inherit `Runner(AgentPool)`, `DesignReviewWorkflow(AgentPool)`, and `DelegateWorkflow(AgentPool)` so existing white-box unit tests keep working unchanged, while sharing one supervision prompt fragment (`prompts/supervise-reviewers.md`) between `orchestrator.md` and `design-caller.md`.

**Tech Stack:** Python ≥ 3.11, PyYAML, `unittest`, `bats`, `herdr` CLI ≥ 0.9.0.

**Spec:** [docs/superpowers/specs/2026-12-03-design-review-and-delegate-design.md](file:///opt/github/zinin/herdr-review/docs/superpowers/specs/2026-12-03-design-review-and-delegate-design.md)

## Global Constraints

- Python ≥ 3.11 with PyYAML only; zero new third-party dependencies.
- Backward-compatible `~/.config/herdr-review/config.yaml`: no required schema changes and no new reserved profile names beyond `orch` and `fixer`.
- `latest` symlink stays review-only; `design-review` uses `latest-design-review` and `delegate` uses `latest-delegate`, updated atomically (`os.replace`) only after launch succeeds.
- Every `skills/<name>/SKILL.md` body stays strictly `< 24_000` bytes, discovers `<runner>` via `realpath "<skill_dir>/../../bin/herdr-review"` (supporting symlinks), uses `BypassSandbox: true` from the first check/resolution call, and contains no `$(...)`, backticks, `$HR`, or shell redirections (`<`, `>`) in fenced `bash` blocks.
- `.antigravity-plugin/plugin.json` has `<= 3` `suggestedPrompts`, maintains three-way metadata/version parity with `.claude-plugin/plugin.json` and `herdr_review/__init__.py` (keep version `0.8.0` until a separate release commit so `tests/bats/status.bats` stays green), and passes `agy plugin validate --strict`.
- Never auto-answer Claude MCP, Claude `--add-dir`, or `agy` trust dialogs; never pick `Always allow` in OpenCode or `agy`; never auto-close a `delegate` tab even when `settings.close_agents_on_finish: true`.
- Preserve 100% pass rate on all existing `tests/unit/test_*.py` and `tests/bats/*.bats` without weakening white-box test assertions.

## Review Focus

1. Running `herdr-review close` or `herdr-review close latest` (or inside a delegated tab where `HERDR_REVIEW_RUN` is unset) after a `delegate` run finishes must never resolve to or close the delegated tab unless explicitly targeted by `<run_dir>` path or `--kind delegate` (pinned in Task 7).
2. A git repository with a real git error (e.g. `dubious ownership` / `safe.directory` or timeout) passed to `design-review` or `delegate` must raise an error, never silently fall back to non-git mode (pinned in Task 1 and Task 2).
3. Invoking `design-review` or `delegate` from `$HOME` or `/` (or `/tmp`, `/var`, `/etc`, `/usr`) outside git must be refused before creating any tab so startup trust-dialog auto-answering can never mark `$HOME` or `/` trusted (pinned in Task 2).
4. Running `herdr-review status` on an active `delegate` run while the worker finishes or fails — or from a different herdr session — must never write `status.json`, overwrite `failed`/`done` state or `--reason`, or rename tabs (pinned in Task 3 and Task 6).
5. Delegating with an external plan file outside the repository (e.g. `~/.claude/plans/p.md`) must preserve the original path as the canonical plan path in `handoff.md` (keeping `superpowers` SDD ledger identity consistent across sessions) while providing the staged copy under `<run_dir>/docs/plan.md` strictly as a read fallback (pinned in Task 6).

---

### Task 1: Foundation Primitives (`gitutil`, `kinds`, `agy`, `status`)

**Files:**
- Modify: `herdr_review/gitutil.py`
- Modify: `herdr_review/kinds.py`
- Modify: `herdr_review/agy.py`
- Modify: `herdr_review/status.py`
- Test: `tests/unit/test_gitutil.py`, `tests/unit/test_kinds.py`, `tests/unit/test_agy.py`, `tests/unit/test_status.py`

**Interfaces:**
- Consumes: existing helpers in `gitutil.py`, `kinds.py`, `agy.py`, `status.py`.
- Produces:
  - `gitutil.try_repo_root(cwd: Path | str) -> Path | None`
  - `kinds.opencode_config(run_dir: Path | str, *, interactive: bool = False) -> dict`
  - `kinds.startup_env(kind: str, run_dir: Path | str, *, interactive: bool = False) -> dict[str, str]`
  - `agy.delegate_rules(runner: Path | str) -> list[str]`
  - `agy.prepare(run_dir: Path, repo: Path, runner: Path | str, agent: str, args: list[str], home: Path, orchestrator: bool = False, extra_allow: Sequence[str] = ()) -> list[str]`
  - `status.PHASES` including `"delegated"` and `"failed"`, and `RunStatus.set_phase(phase: str, *, allowed_phases: tuple[str, ...] | None = None) -> None`

- [ ] **Step 1: Write failing unit tests for all four primitive extensions**

In `tests/unit/test_gitutil.py`, add tests:
```python
def test_try_repo_root_returns_path_in_repo_and_none_outside(self):
    # inside a git repo -> Path == repo.resolve()
    # inside a plain temp dir -> None

def test_try_repo_root_raises_on_dubious_ownership_not_none(self):
    # mock gitutil._run returning returncode=128, stderr="fatal: detected dubious ownership in repository at '/x'"
    # assertRaises(GitError) — Review Focus #2
```

In `tests/unit/test_kinds.py`, add tests:
```python
def test_opencode_interactive_keeps_question_env_and_project_config(self):
    cfg = opencode_config(Path("/runs/p/r1"), interactive=True)
    self.assertEqual(cfg["permission"], {"external_directory": {"/runs/p/r1/*": "allow"}})
    self.assertEqual(startup_env("opencode", Path("/runs/p/r1"), interactive=True),
                     {"OPENCODE_CONFIG": "/runs/p/r1/opencode.json"})
    self.assertEqual(startup_env("claude", Path("/runs/p/r1"), interactive=True), {})
```

In `tests/unit/test_agy.py`, add tests:
```python
def test_delegate_rules_and_extra_allow_merge_permissions_without_orchestrator(self):
    rules = agy.delegate_rules("/opt/hr/bin/herdr-review")
    self.assertIn('command("/opt/hr/bin/herdr-review" run finish)', rules)
    self.assertIn('command("/opt/hr/bin/herdr-review" run fail)', rules)
    self.assertIn('command("/opt/hr/bin/herdr-review" run notify)', rules)
    self.assertTrue(all("exclusive" not in r for r in rules))
    # agy.prepare(..., orchestrator=False, extra_allow=rules) merges user + profile + rules into settings["permissions"]["allow"]
```

In `tests/unit/test_status.py`, add tests:
```python
def test_set_phase_supports_delegated_failed_and_per_kind_allowed_phases(self):
    # RunStatus.set_phase("delegated", allowed_phases=("starting", "delegated", "finished", "failed", "aborted")) succeeds
    # RunStatus.set_phase("failed", allowed_phases=...) sets finished_at and phase="failed"
    # RunStatus.set_phase("delegated", allowed_phases=("starting", "reviewing", "finished", "aborted")) raises StatusError
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_gitutil tests.unit.test_kinds tests.unit.test_agy tests.unit.test_status -v`
Expected: FAIL (missing `try_repo_root`, `interactive` keyword, `delegate_rules`/`extra_allow`, `allowed_phases`).

- [ ] **Step 3: Implement the four primitive extensions**

- `herdr_review/gitutil.py`: add `try_repo_root(cwd: Path | str) -> Path | None` invoking git with `LC_ALL=C` (`_git_env()` copy with `LC_ALL="C"`): on `returncode == 0` return `Path(p.stdout.strip())`; on non-zero exit with `"not a git repository"` in `p.stderr.lower()` return `None`; otherwise raise `GitError(f"git rev-parse --show-toplevel failed: {p.stderr.strip()}")`.
- `herdr_review/kinds.py`: add `*, interactive: bool = False` to `opencode_config()` and `startup_env()`. Default `False` preserves existing behavior verbatim; `True` drops `read` and `question` denies from `opencode_config` (keeping `external_directory: {f"{run_dir}/*": "allow"}`) and drops `OPENCODE_PROJECT_CONFIG_ENV` from `startup_env`.
- `herdr_review/agy.py`: add `delegate_rules(runner: Path | str) -> list[str]` returning `command(<r> run <sub>)` for `r in (f'"{runner}"', str(runner))` and `sub in ("finish", "fail", "notify")`. Update `prepare(..., orchestrator: bool = False, extra_allow: Sequence[str] = ())` so `allow = (orchestrator_rules(runner) if orchestrator else []) + list(extra_allow)` and `permissions` is merged whenever `allow` is non-empty.
- `herdr_review/status.py`: add `"delegated"` and `"failed"` to `PHASES`; update `set_phase(self, phase: str, *, allowed_phases: tuple[str, ...] | None = None) -> None` validating against `allowed = allowed_phases or PHASES` and setting `finished_at` when `phase in ("finished", "failed")`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.unit.test_gitutil tests.unit.test_kinds tests.unit.test_agy tests.unit.test_status -v`
Expected: PASS (all old and new tests green).

- [ ] **Step 5: Commit**

```bash
git add herdr_review/gitutil.py herdr_review/kinds.py herdr_review/agy.py herdr_review/status.py tests/unit/test_gitutil.py tests/unit/test_kinds.py tests/unit/test_agy.py tests/unit/test_status.py
git commit -m "feat: extend gitutil, kinds, agy, and status primitives for multi-kind runs"
```

---

### Task 2: Shared Run Setup & Single-Tab Startup (`session.py` + thin `launch.py`)

**Files:**
- Create: `herdr_review/session.py`
- Modify: `herdr_review/launch.py`
- Test: `tests/unit/test_session.py`, `tests/unit/test_launch.py`

**Interfaces:**
- Consumes: `gitutil.try_repo_root`, `kinds.startup_args`/`startup_env`/`opencode_config`/`left_out_add_dirs`, `agy.prepare`/`load_settings`/`split_settings`/`confirms`/`read_state`, `dialogs.mcp_check`/`resolve_startup_dialog`/`MCP_UNCHECKED`, `status.RunStatus`, `herdr.Herdr`.
- Produces (in `herdr_review/session.py`):
  - `SessionError(Exception)`
  - `@dataclass(frozen=True) class RunKindSpec`: `kind`, `id_prefix`, `tab_prefix`, `latest_name`, `phases`, `closable_phases`, `interactive_opencode`, `auto_close_allowed`
  - `RUN_KINDS: dict[str, RunKindSpec]` (`"review"`, `"design-review"`, `"delegate"`) and `spec_for(kind_or_run: str | Mapping | None) -> RunKindSpec`
  - `check_herdr_env(herdr: Herdr, environ: Mapping[str, str], runner_path: Path) -> str` (returns `workspace_id`)
  - `resolve_workspace(cwd: Path, *, require_git: bool, allow_unsafe_root: bool = False, environ: Mapping[str, str] = os.environ) -> tuple[Path, bool]`
  - `new_run_id(prefix: str = "hr", rng: random.Random | None = None) -> str`
  - `basename_slug(root: Path) -> str` and `project_slug(root: Path) -> str`
  - `stage_doc(path: Path, role_name: str, workdir: Path, run_dir: Path) -> tuple[Path, bool]`
  - `stage_text(text: str, run_dir: Path, rel_path: str) -> Path`
  - `unfinished_runs(project_dir: Path) -> list[str]`
  - `collect_secrets(cfg: Config, environ: Mapping[str, str]) -> list[str]`
  - `make_logger(log_path: Path, prefix: str) -> Callable[[str], None]`
  - `profile_spec(cfg: Config, profile: str, name: str, runs_dir: Path, agent_dir: Path) -> dict`
  - `validate_agy_profiles(cfg: Config, profiles: Iterable[str], workdir: Path, home: Path) -> None`
  - `write_opencode_config(run_dir: Path, specs: Iterable[dict], *, interactive: bool = False) -> None`
  - `atomic_symlink(link_path: Path, target: str) -> None`
  - `update_latest_link(project_dir: Path, run_dir: Path, run_kind: str) -> str | None` (returns warning text on OSError, else `None`)
  - `start_single_tab_agent(*, herdr: Herdr, status: RunStatus, run_dir: Path, workspace_id: str, workdir: Path, spec: dict, tab_label: str, env: dict[str, str], prompt_text: str, role_label: str, log: Callable[[str], None], status_record_cb: Callable[[str, str], None], timeout_ms: int = 60000) -> tuple[str, str]` (returns `(tab_id, pane_id)`)

- [ ] **Step 1: Write failing tests in `tests/unit/test_session.py`**

Cover:
- `test_spec_for_defaults_legacy_runs_to_review_and_exposes_all_three_kinds`: checks `id_prefix`, `tab_prefix`, `latest_name` (`"latest"`, `"latest-design-review"`, `"latest-delegate"`), `closable_phases`, `interactive_opencode`, `auto_close_allowed` (`False` for `"delegate"`).
- `test_resolve_workspace_refuses_home_and_root_outside_git` *(Review Focus #3)*: non-git `$HOME`, `/`, `/tmp`, `/var`, `/etc`, `/usr` raise `SessionError`; a nested project temp dir succeeds with `is_git=False`; `allow_unsafe_root=True` permits `status`/`close` lookup.
- `test_resolve_workspace_propagates_real_git_error_when_non_git_allowed` *(Review Focus #2)*: mocked `try_repo_root` raising `GitError("dubious ownership")` raises `SessionError`, never returns `(cwd, False)`.
- `test_stage_doc_keeps_in_repo_path_and_copies_external_by_role`: in-repo returns `(resolved, False)`; external copies to `<run_dir>/docs/design.md` (preserving suffix, mode `0o600` for `stage_text`) and returns `(copy_path, True)`.
- `test_atomic_symlink_replaces_existing_link_atomically`: verifies `update_latest_link` writes `latest` only for `"review"`, `latest-design-review` for `"design-review"`, `latest-delegate` for `"delegate"`, replacing existing targets without losing the link.
- `test_unfinished_runs_worded_per_kind_and_skips_failed_delegate`: unfinished `review` / `design-review` / `delegate` produce distinct warnings; `finished`, `aborted`, and `failed` delegate runs do not warn.
- `test_start_single_tab_agent_refuses_codex_update_screen_without_prompting`: when `mcp_check` sees `codex_update=True` or `codex_updating=True`, `start_single_tab_agent` sends NO `agent_prompt`, marks `status` `"aborted"`, leaves tab open, and raises `SessionError` naming Codex update and `Run directory:`.

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest tests.unit.test_session -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'herdr_review.session'`).

- [ ] **Step 3: Implement `herdr_review/session.py` and slim `herdr_review/launch.py`**

- Implement `session.py` with the exact `Produces:` signatures above. In `resolve_workspace()`, check `Path(cwd).resolve()` against `{Path("/"), Path(environ.get("HOME") or Path.home()).resolve(), Path("/tmp").resolve(), Path("/var").resolve(), Path("/etc").resolve(), Path("/usr").resolve()}` when `not is_git and not allow_unsafe_root`. In `atomic_symlink()`, create `<link>.<pid>.tmp` symlink and call `os.replace(tmp, link_path)` with `tmp.unlink(missing_ok=True)` in `finally`.
- Refactor `herdr_review/launch.py` to delegate preflight, `project_slug`/`basename_slug`, `new_run_id`, `_unfinished_runs`, secret collection, `agy` validation, `opencode.json` write, orchestrator single-tab launch, and atomic `latest` update to `session.py` (wrapping `SessionError` as `LaunchError`). Re-export `basename_slug`, `project_slug`, `new_run_id`, `_unfinished_runs` so all existing imports stay valid. Record `"run_kind": "review"` and `"is_git": True` in `run.json`.

- [ ] **Step 4: Run session + launch unit tests**

Run: `python3 -m unittest tests.unit.test_session tests.unit.test_launch -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add herdr_review/session.py herdr_review/launch.py tests/unit/test_session.py
git commit -m "refactor: extract shared run setup and single-tab startup into session.py"
```

---

### Task 3: Shared `AgentPool` Base Class (`pool.py` + `class Runner(AgentPool)`)

**Files:**
- Create: `herdr_review/pool.py`
- Modify: `herdr_review/runner.py`
- Test: `tests/unit/test_pool.py`, `tests/unit/test_runner_start.py`, `tests/unit/test_runner_wait.py`, `tests/unit/test_runner_collect.py`, `tests/unit/test_runner_close.py`, `tests/unit/test_runner_codex_update.py`, `tests/unit/test_runner_queue.py`

**Interfaces:**
- Consumes: `session.spec_for`, `session.RunKindSpec`, `status.RunStatus`, `herdr.Herdr`, `dialogs.*`, `agy.*`, `kinds.startup_env`, `exclusive.*`, `layout.plan_grid`/`fixer_split`, `gitutil.*`.
- Produces (in `herdr_review/pool.py`):
  - `RunnerError(Exception)`
  - `template_filler_lines(template_name: str = "reviewer.md") -> set[str]`
  - `check_review_file(path: Path, template_name: str = "reviewer.md") -> tuple[bool, str]`
  - `retry_text(path: str, why: str, prompt: str | None = None) -> str`
  - `class AgentPool`:
    - `__init__(self, run_dir: Path, herdr: Herdr | None = None, poll_sec: float = 5.0, clock=time.monotonic, sleep=time.sleep, wall_clock=time.time)`
    - `self.spec: RunKindSpec`, `self.run_kind: str`, `self.status: RunStatus`, `self.run: dict`
    - `_call_load_config(self, environ: Mapping[str, str])` (default calls `config.load_config(environ=environ)`; `Runner` overrides to call `herdr_review.runner.load_config(environ=environ)`)
    - `_label(name, state)`, `_relabel(name, state)`, `_check_tab(tab, who)` using `self.spec.tab_prefix`
    - `start_reviewers_pool(self, *, record_tree_hash: bool = True, abort_on_place_error: bool = False) -> dict` (rolls back tabs on placement failure; marks `aborted` with `Run directory:` only when `abort_on_place_error=True`, preserving retryability for `Runner`)
    - `wait(self, agent: str | None = None, checkin_sec: float | None = None) -> dict`
    - `collect_reviewers(self, *, template_name: str = "reviewer.md", check_drift: bool = True) -> dict`
    - `prompt(self, name: str, file: str | None = None, retry: bool = False) -> dict`
    - `fail(self, name: str, reason: str) -> dict`
    - `autodecide(self) -> dict`
    - `notify(self, title: str, body: str | None = None, sound: str | None = None, *, relabel_orch: bool = True) -> dict`
    - `phase(self, name: str) -> dict` (validates against `self.spec.phases`)
    - `live_agent_view(self, name: str, environ: Mapping[str, str]) -> dict | None` (strictly read-only; returns `None` unless herdr session matches `run.json`!)
    - `close(self, force: bool = False, environ: Mapping[str, str] | None = None) -> dict` (uses `self.spec.closable_phases` at both initial guard and post-close force-abort check; verifies `self.spec.tab_prefix`)
    - `_log_commits(self) -> list[str] | None`, `_stop_queue_holder(self, agent=None)`, `_remove_scratch(self)`

- [ ] **Step 1: Write failing tests in `tests/unit/test_pool.py`**

Cover:
- `test_tab_prefix_derived_from_run_kind_and_checked_in_close`: `design-review` labels tabs `dr-<id>: <profile> ⏳` and `_check_tab` rejects `rv-<id>: …` as `"foreign"`; legacy run without `run_kind` uses `rv-`.
- `test_check_review_file_rejects_design_reviewer_placeholders`: passing `template_name="design-reviewer.md"` rejects an assessment containing only placeholder lines from `design-reviewer.md` (mocked or real template once Task 4 lands — test with a temp `PROMPTS_DIR` patch so Task 3 is self-contained!).
- `test_wait_respects_checkin_sec_override`: `pool.wait(checkin_sec=10)` returns `reason="checkin"` after 10 s instead of `run.json["checkin_sec"]` (300 s).
- `test_phase_validates_against_run_kind_phases`: `review` pool rejects `phase("delegated")` and `phase("failed")`; `design-review` rejects `phase("fixing")`.
- `test_close_uses_closable_phases_and_preserves_failed_phase`: closing a `delegate` run in `"failed"` phase succeeds without `--force` and keeps `phase == "failed"` (does NOT rewrite to `"aborted"`).
- `test_live_agent_view_is_read_only_and_checks_session` *(Review Focus #4)*:
  - When `HERDR_SOCKET_PATH`/`HERDR_SESSION` mismatches `run.json` (or `run.json` recorded neither), returns `None` and makes zero `herdr` calls.
  - When session matches, returns live `{state, reason, background}` (including `agy` confirm / `grok` background / `agent_not_found` → `gone`) while `status.json` on disk stays byte-for-byte identical and zero `tab_rename` / `stop_holder` calls occur.

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest tests.unit.test_pool -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'herdr_review.pool'`).

- [ ] **Step 3: Implement `herdr_review/pool.py` and convert `herdr_review/runner.py` to `class Runner(AgentPool)`**

- Move the generic pool engine from `runner.py` into `pool.py`, parameterized by `self.spec = spec_for(self.run)`.
  - In `AgentPool._agent_env()`, pass `interactive=self.spec.interactive_opencode` to `startup_env()`.
  - In `AgentPool.start_reviewers_pool(record_tree_hash=True, abort_on_place_error=False)`, catch `RunnerError` during `_place_tabs`/`_place_grid` after rollback; when `abort_on_place_error=True`, mark `status` `"aborted"` with `abort_reason` before re-raising with `Run directory: <run_dir>` (leaving `Runner`'s `abort_on_place_error=False` path retryable as required by `test_partial_tab_create_rolls_back_and_allows_retry`).
  - In `AgentPool.live_agent_view(name, environ)`: require explicit recorded `herdr_socket_path` or `herdr_session` in `self.run` matching `environ`; call `herdr.agent_get(name)` once (no retries, no writes, no tab renames); interpret `agent_not_found` → `state="gone", reason="agent exited"`, `agy.confirms` → `state="blocked"`, `agy.busy_line` / `grok_background` → `state="working", background=…`, else live status.
- In `herdr_review/runner.py`: define `class Runner(AgentPool)` overriding `_call_load_config` (calling `load_config` in `runner`'s module globals), `start_reviewers()` (calling `start_reviewers_pool(record_tree_hash=True)`), `collect()` (calling `collect_reviewers(template_name="reviewer.md", check_drift=True)`), `start_fixer()`, and `finish(commits)`. Re-export `RunnerError`, `check_review_file`, `retry_text`, `template_filler_lines`, `DRIFT_GONE`, `DRIFT_NOTHING_NEW_OR_GONE`, `BUSY_GRACE_SEC`, `SCREEN_BUSY_LIMIT_SEC`.

- [ ] **Step 4: Run `test_pool.py` and ALL existing runner & CLI tests**

Run: `python3 -m unittest tests.unit.test_pool tests.unit.test_runner_start tests.unit.test_runner_wait tests.unit.test_runner_collect tests.unit.test_runner_close tests.unit.test_runner_codex_update tests.unit.test_runner_queue tests.unit.test_cli -v`
Expected: PASS (100% of existing white-box tests pass untouched).

- [ ] **Step 5: Commit**

```bash
git add herdr_review/pool.py herdr_review/runner.py tests/unit/test_pool.py
git commit -m "refactor: extract AgentPool base class into pool.py with Runner subclass"
```

---

### Task 4: Prompt Templates & Shared Supervision Fragment

**Files:**
- Create: `prompts/supervise-reviewers.md`
- Create: `prompts/design-reviewer.md`
- Create: `prompts/design-caller.md`
- Create: `prompts/delegate.md`
- Create: `prompts/agy-delegate.md`
- Create: `prompts/codex-delegate.md`
- Modify: `prompts/orchestrator.md`
- Modify: `herdr_review/scope.py`
- Modify: `herdr_review/launch.py` (pass `SUPERVISION_RULES` when rendering `orchestrator.md`)
- Test: `tests/unit/test_prompts.py`

**Interfaces:**
- Consumes: `render.render_file`, `PROMPTS_DIR`.
- Produces (in `herdr_review/scope.py`):
  - `supervision_rules(runner: Path | str, run_dir: Path | str, checkin_sec: int, *, fixer_rule: str = "") -> str`
  - `design_workspace_rules(is_git: bool, workdir: Path | str, scratch_dir: Path | str) -> str`
  - `kind_rules(kind: str, role: str, runner: Path | str) -> str` extended for `role == "delegate"` (`"agy"` → `prompts/agy-delegate.md`, `"codex"` → `prompts/codex-delegate.md`, others → `""`).

- [ ] **Step 1: Write failing tests in `tests/unit/test_prompts.py`**

Update `EXPECTED` placeholder map for all 6 new templates and `orchestrator.md`, and add tests:
- `test_supervision_fragment_is_identical_in_orchestrator_and_design_caller`: renders `orchestrator.md` and `design-caller.md` with the same `RUNNER`/`RUN_DIR`/`CHECKIN_SEC` and asserts every core safety phrase (Claude MCP refusal, Claude `--add-dir` refusal, `agy` trust refusal, OpenCode `Allow once`/`esc` never `Always allow`, `agy` never "always allow", `git worktree add` refusal, Codex startup-update rules, Grok background/queue rules, stuck-agent double-`esc` for OpenCode) is present verbatim in BOTH.
- `test_design_reviewer_prompt_git_and_non_git_variants`: checks all 5 headings (`### Strengths`, `### Critical Issues`, `### Important Issues`, `### Minor Issues`, `### Assessment`, `**Ready to proceed:**`), read-only hard rules, `git clone` in `is_git=True` variant, and absence of `git clone`/`git diff` in `is_git=False` variant.
- `test_design_caller_prompt_has_per_host_wait_rules_and_triage_protocol`: checks Claude/OpenCode longer timeout, `agy` background wakeup without timers, Codex escalation, `run reviews`, non-blocking drift note, editing original files without auto-commit, one-by-one DISPUTED protocol, `autodecide` + `/herdr-review:auto-decide` handling, `run finish`.
- `test_delegate_prompt_enforces_superpowers_gate_workspace_ledger_and_stop_boundary`: asserts:
  - host-aware availability check (namespaced & un-namespaced skill names) + subagent tool check in `subagent` mode + zero manual fallback + `run fail` on missing skill;
  - explicit workspace declaration skipping `superpowers:using-git-worktrees`;
  - canonical plan path + optional staged read fallback;
  - explicit stop BEFORE `superpowers:finishing-a-development-branch` (no merge/push/PR/`git rm docs/superpowers/`) + `run finish`.
- `test_delegate_kind_rules_for_agy_and_codex`: asserts `kind_rules("agy", "delegate", runner)` includes `BypassSandbox`, no `$()`/redirections, `CLAUDE.md`, AND mandatory propagation of `BypassSandbox` + `CLAUDE.md` into every subagent brief; asserts `kind_rules("codex", "delegate", runner)` instructs escalation for `"{RUNNER}" run …`; other kinds return `""`.

- [ ] **Step 2: Run prompt tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_prompts -v`
Expected: FAIL (missing templates / missing `supervision_rules` / `design_workspace_rules`).

- [ ] **Step 3: Create the 6 prompt files and update `orchestrator.md`, `scope.py`, and `launch.py`**

- Extract the shared Phase 1 status + Codex update + Phase 2 wait/collect/dialog rules from `prompts/orchestrator.md` into `prompts/supervise-reviewers.md` with placeholder `{FIXER_DIALOG_RULE}` (populated only for `orchestrator.md`, empty for `design-caller.md`) so every existing `test_prompts.py` assertion on `orchestrator.md` remains 100% intact.
- Write `prompts/design-reviewer.md`, `prompts/design-caller.md`, `prompts/delegate.md`, `prompts/agy-delegate.md`, `prompts/codex-delegate.md` matching Sections 5.5, 5.6, 6.3, and 7.3 of the spec verbatim.
- Implement `supervision_rules()`, `design_workspace_rules()`, and extend `kind_rules()` in `herdr_review/scope.py`.
- Update `herdr_review/launch.py` to pass `SUPERVISION_RULES` when rendering `orchestrator.md`, and update existing `orchestrator.md` test renderings in `tests/unit/test_prompts.py` to populate `SUPERVISION_RULES = supervision_rules(values["RUNNER"], values["RUN_DIR"], values["CHECKIN_SEC"], fixer_rule=...)` so every existing orchestrator test exercises the shared fragment.

- [ ] **Step 4: Run prompt + launch tests to verify they pass**

Run: `python3 -m unittest tests.unit.test_prompts tests.unit.test_launch -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add prompts/ herdr_review/scope.py herdr_review/launch.py tests/unit/test_prompts.py
git commit -m "feat: add shared supervision fragment and design-review/delegate prompt templates"
```

---

### Task 5: Design Review Workflow (`herdr_review/design_review.py`)

**Files:**
- Create: `herdr_review/design_review.py`
- Test: `tests/unit/test_design_review.py`

**Interfaces:**
- Consumes: `session.*`, `pool.AgentPool`, `pool.RunnerError`, `scope.supervision_rules`/`design_workspace_rules`/`exclusive_rules`/`kind_rules`, `render.render_file`, `status.RunStatus`, `config.Config`.
- Produces (in `herdr_review/design_review.py`):
  - `DesignReviewError(Exception)`
  - `@dataclass class DesignReviewOptions`: `preset: str | None = None`, `reviewers: list[str] | None = None`, `design: str | None = None`, `plan: str | None = None`, `draft_file: str | None = None`, `context_file: str | None = None`, `notes: str | None = None`, `notes_file: str | None = None`, `autodecide: bool | None = None`
  - `prepare_design_review(opts: DesignReviewOptions, cfg: Config, herdr: Herdr, environ: Mapping[str, str], cwd: Path, runner_path: Path, *, which=shutil.which, run_id: str | None = None, now=time.time) -> dict`
  - `class DesignReviewWorkflow(AgentPool)`:
    - `start_reviewers(self) -> dict` (records `tree_hash_before` iff `self.run.get("is_git")`, places tabs with `role="reviewer"` and `abort_on_place_error=True`)
    - `collect(self) -> dict` (calls `collect_reviewers(template_name="design-reviewer.md", check_drift=bool(self.run.get("is_git")))`)
    - `reviews(self) -> dict` (`{"reviews": {profile: {"path": str, "content": str}}, "missing": [...]}`)
    - `caller(self) -> dict` (`{"path": str, "content": str}`)
    - `finish(self, report_file: str | None = None) -> dict` (no git commits; when `report_file` is given, copies it to `<run_dir>/report.md`; notification `herdr-review: дизайн-ревью готово`; closes tabs iff `close_agents_on_finish`; removes `scratch/`)
    - `start_fixer(self) -> dict` (raises `RunnerError`)

- [ ] **Step 1: Write failing unit tests in `tests/unit/test_design_review.py`**

Cover:
- `test_validation_requires_target_and_rejects_mutually_exclusive_notes_or_missing_files`: fails cleanly when none of `design`/`plan`/`draft_file` is given, when both `notes` and `notes_file` are given, when any file path does not exist, or when `cwd` is non-git `$HOME`.
- `test_prepare_stages_external_docs_renders_prompts_and_updates_latest_design_review_only`:
  - creates `drXXXX` run dir, `layout: "tabs"` (even when `cfg.settings.layout == "grid"`!), `run_kind: "design-review"`;
  - stages external `--design`, `--draft-file`, `--context-file` into `docs/design.md`, `docs/draft.md`, `docs/context.md`;
  - renders `prompts/<profile>.md` and `caller.md`;
  - updates `latest-design-review` symlink and leaves `latest` untouched!
- `test_two_step_workflow_start_wait_collect_reviews_and_finish_in_git_repo`:
  - `start_reviewers()` records `tree_hash_before`, creates `dr-<id>: <profile>` tabs with `role: "reviewer"`;
  - `collect()` validates against `design-reviewer.md` (rejecting unedited `design-reviewer.md` placeholders!) and reports non-blocking git drift if a file changed;
  - `reviews()` and `caller()` return exact file contents;
  - `finish()` skips git commits, sends `herdr-review: дизайн-ревью готово`, honors `close_agents_on_finish`, removes `scratch/`.
- `test_non_git_workspace_skips_drift_and_renders_non_git_prompt`: runs full prepare → start → collect → finish in a plain non-git temp directory (`is_git=False`, `tree_hash_before=None`, `drift=False`).
- `test_start_fixer_rejected_on_design_review`: raises `RunnerError`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_design_review -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'herdr_review.design_review'`).

- [ ] **Step 3: Implement `herdr_review/design_review.py`**

Implement `DesignReviewError`, `DesignReviewOptions`, `prepare_design_review()`, and `DesignReviewWorkflow(AgentPool)` per Section 6 of the spec. Always set `"layout": "tabs"` in `run.json` regardless of `cfg.settings.layout`. In `prepare_design_review()`, store both `original` and `staged` paths in `run.json["docs"]` so `caller.md` explicitly tells the calling session to edit original paths during triage.

- [ ] **Step 4: Run design-review tests to verify they pass**

Run: `python3 -m unittest tests.unit.test_design_review -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add herdr_review/design_review.py tests/unit/test_design_review.py
git commit -m "feat: add design-review workflow and DesignReviewWorkflow facade"
```

---

### Task 6: Delegate Execution Workflow (`herdr_review/delegate.py`)

**Files:**
- Create: `herdr_review/delegate.py`
- Test: `tests/unit/test_delegate.py`

**Interfaces:**
- Consumes: `session.*`, `pool.AgentPool`, `pool.RunnerError`, `agy.delegate_rules`/`prepare`, `kinds.startup_env(..., interactive=True)`, `scope.kind_rules`, `render.render_file`, `gitutil.current_branch`/`head_commit`.
- Produces (in `herdr_review/delegate.py`):
  - `DelegateError(Exception)`
  - `SKILL_FOR_MODE: dict[str, str]` (`"subagent"` → `"superpowers:subagent-driven-development"`, `"native"` → `"superpowers:executing-plans"`)
  - `@dataclass class DelegateOptions`: `profile: str`, `mode: str`, `plan: str`, `design: str | None = None`, `context_file: str | None = None`, `instructions: str | None = None`, `instructions_file: str | None = None`, `focus: bool = False`
  - `launch_delegate(opts: DelegateOptions, cfg: Config, herdr: Herdr, environ: Mapping[str, str], cwd: Path, runner_path: Path, *, which=shutil.which, run_id: str | None = None, now=time.time) -> dict`
  - `class DelegateWorkflow(AgentPool)`:
    - `finish(self) -> dict` (accepted from `delegated`/`aborted`; computes commits via `_log_commits()` when `is_git`; sets `phase: "finished"`, agent `"done"`, relabels `dl-<id>: <profile> ✓`, sends `done` notification; **NEVER closes tab**)
    - `fail(self, name: str, reason: str) -> dict` (accepted from `delegated`/`aborted`; marks agent `"failed"`, relabels `dl-<id>: <profile> ✗`, sets `phase: "failed"`, clears `waiting_for_user`, sends failure notification directly with `sound="done"`)
    - `notify(self, title: str, body: str | None = None, sound: str | None = None) -> dict` (relabels worker tab ` ❓` on `sound == "request"`)
    - `close(self, force: bool = False, environ: Mapping[str, str] | None = None) -> dict` (if `phase == "delegated"` and `tab_get` returns `tab_not_found`, marks `aborted` without requiring `--force`)
    - `start_reviewers`, `start_fixer`, `collect`, `autodecide` raise `RunnerError`.

- [ ] **Step 1: Write failing unit tests in `tests/unit/test_delegate.py`**

Cover:
- `test_validation_checks_profile_mode_plan_and_unsafe_non_git_root`: rejects unknown profile, invalid mode, missing plan file, both `instructions` + `instructions_file`, non-git `$HOME`.
- `test_launch_delegate_creates_clean_env_interactive_opencode_and_agy_allow_rules`:
  - tab label `dl-<id>: <profile>`, `--no-focus` by default (`--focus` when requested);
  - tab `env` does **NOT** contain `HERDR_REVIEW_RUN`, `HERDR_REVIEW_AGENT`, or `GIT_OPTIONAL_LOCKS`;
  - `opencode` profile writes interactive `opencode.json` (no `question: deny`, no `.env` deny) and sets `OPENCODE_CONFIG` without `OPENCODE_DISABLE_PROJECT_CONFIG`;
  - `agy` profile merges `agy.delegate_rules(runner)` into `permissions.allow` and renders `agy-delegate.md` into `handoff.md`;
  - `claude` profile keeps standard session `--settings` (`enableAllProjectMcpServers`, `attribution.commit: ""`, `additionalDirectories`);
  - updates `latest-delegate` atomically and leaves `latest` untouched!
- `test_external_plan_keeps_canonical_path_and_stages_fallback` *(Review Focus #5)*: external `--plan` is copied to `<run_dir>/docs/plan.md`, and `handoff.md` names the **original** absolute path as canonical plan path and the staged copy strictly as read fallback.
- `test_startup_failure_aborts_leaves_tab_open_and_preserves_latest_delegate`: refused MCP dialog or Codex update screen marks `status.json` `"aborted"`, does NOT touch `latest-delegate`, prints `Run directory:`.
- `test_finish_from_delegated_and_aborted_records_commits_and_never_closes_tab`: even when `close_agents_on_finish=True` in `run.json`, `finish()` computes commits via `_log_commits()`, relabels `dl-<id>: <profile> ✓`, sends notification, and returns `closed: []` with zero `tab_close` calls. Works from both `"delegated"` and `"aborted"`.
- `test_fail_marks_failed_keeps_cross_label_and_notifies`: `fail()` sets `phase: "failed"`, `waiting_for_user: False`, relabels ` ✗`, and sends notification without setting ` ❓`.
- `test_status_refresh_does_not_overwrite_finish_or_fail` *(Review Focus #4)*: calling `live_agent_view` on a `delegate` run does not modify `status.json` or overwrite a concurrent `run finish`/`run fail`.
- `test_close_handles_already_gone_tab_without_force`: when `phase == "delegated"` and `herdr.tab_get` returns `tab_not_found`, `close(force=False)` marks `"aborted"` and succeeds with `already_closed: [tab_id]`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_delegate -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'herdr_review.delegate'`).

- [ ] **Step 3: Implement `herdr_review/delegate.py`**

Implement `DelegateError`, `SKILL_FOR_MODE`, `DelegateOptions`, `launch_delegate()`, and `DelegateWorkflow(AgentPool)` per Section 7 of the spec. Keep `claude` session `--settings` unified via `kinds.startup_args()` (user decision 3/3). Build clean tab env with only `startup_env(kind, run_dir, interactive=True)`, `cfg.profiles[profile].env`, and launch config-path overrides (`HERDR_REVIEW_CONFIG` / `XDG_CONFIG_HOME`) — omitting `HERDR_REVIEW_RUN`, `HERDR_REVIEW_AGENT`, and `GIT_OPTIONAL_LOCKS`.

- [ ] **Step 4: Run delegate tests to verify they pass**

Run: `python3 -m unittest tests.unit.test_delegate -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add herdr_review/delegate.py tests/unit/test_delegate.py
git commit -m "feat: add delegate workflow and DelegateWorkflow facade"
```

---

### Task 7: CLI Wiring & End-to-End Bats Coverage (`cli.py` + `tests/bats/`)

**Files:**
- Modify: `herdr_review/cli.py`
- Modify: `tests/unit/test_cli.py`
- Create: `tests/bats/design_review.bats`
- Create: `tests/bats/delegate.bats`

**Interfaces:**
- Consumes: `session.spec_for`, `session.resolve_workspace`, `design_review.DesignReviewOptions`/`prepare_design_review`/`DesignReviewWorkflow`/`DesignReviewError`, `delegate.DelegateOptions`/`launch_delegate`/`DelegateWorkflow`/`DelegateError`, `runner.Runner`.
- Produces (CLI commands in `herdr_review/cli.py`):
  - `herdr-review design-review [--preset|--reviewers] [--design] [--plan] [--draft-file] [--context-file] [--notes|--notes-file] [--autodecide|--no-autodecide] [--json]`
  - `herdr-review delegate --profile NAME --mode subagent|native --plan PATH [--design] [--context-file] [--instructions|--instructions-file] [--focus] [--json]`
  - `herdr-review status [DIR] [--run DIR] [--kind review|design-review|delegate] [--json]`
  - `herdr-review close [DIR] [--run DIR] [--kind review|design-review|delegate] [--force] [--json]`
  - `herdr-review run wait [--agent NAME] [--checkin SEC] [--run DIR]`
  - `herdr-review run reviews [--run DIR]`, `herdr-review run caller [--run DIR]`, and `herdr-review run finish [--commits ...] [--report-file PATH] [--run DIR]`
  - `resolve_status_run_dir(arg, environ, cwd, *, kind=None) -> Path`
  - `workflow_for(run_dir: Path, *, poll_sec: float = 5.0) -> AgentPool`

- [ ] **Step 1: Write failing unit tests in `tests/unit/test_cli.py` and e2e tests in `tests/bats/design_review.bats` & `tests/bats/delegate.bats`**

In `tests/unit/test_cli.py`, add tests:
- `test_design_review_and_delegate_flags_parse`: verifies all new CLI arguments, mutual exclusion (`--notes`/`--notes-file`, `--instructions`/`--instructions-file`, `--autodecide`/`--no-autodecide`), `--checkin` validation (`seconds(zero_ok=False)`), `run reviews`, `run caller`, `--kind` choices.
- `test_resolve_status_run_dir_with_kind_and_herdr_review_run_precedence`:
  - `--kind review` ignores `HERDR_REVIEW_RUN` pointing at a `delegate` run and resolves `latest`;
  - `--kind design-review` resolves `latest-design-review`; `--kind delegate` resolves `latest-delegate`;
  - non-git directory resolves `<runs_dir>/<project_slug(cwd)>/latest-design-review`.
- `test_close_refuses_delegate_unless_explicitly_targeted` *(Review Focus #1)*:
  - When `HERDR_REVIEW_RUN` points at a `finished` delegate run and user calls `main(["close"])` without `--kind delegate` or explicit path → exits 1 with explicit message explaining to pass `--kind delegate` or the run directory, and makes zero `tab_close` calls!
  - Calling `main(["close", "--kind", "delegate"])` or `main(["close", str(delegate_run_dir)])` succeeds!
- `test_status_text_formatted_per_run_kind_and_live_delegate_overlay`: verifies `design-review` header (`workdir:`, no `branch: None → None`, no «в панели оркестратора`), `delegate` header (`(delegate: subagent)` + live overlay from `live_agent_view` without writing `status.json`), and `review` unchanged.
- Verify existing `test_cli.py` `mock.patch("herdr_review.cli.Runner")` tests still pass!

Create `tests/bats/design_review.bats` (full two-step fake-herdr pipeline: `design-review --json` → `run caller` → `run start-reviewers` → `run wait` → `run collect` → `run reviews` → `run autodecide` → `run finish` → `status --kind design-review` → `close --kind design-review`; plus non-git workspace run) and `tests/bats/delegate.bats` (full fake-herdr pipeline: `delegate --json` → verifies clean env without `HERDR_REVIEW_RUN` → `status --kind delegate` → `run finish` leaves tab open even with `close_agents_on_finish` → `close` without `--kind delegate` refuses → `close --kind delegate` succeeds; plus `run fail` gate-failure flow).

- [ ] **Step 2: Run CLI unit tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_cli -v`
Expected: FAIL (new subcommands / `--kind` / `--checkin` not wired yet).

- [ ] **Step 3: Implement CLI wiring in `herdr_review/cli.py`**

- Add `design-review`, `delegate`, `run reviews`, `run caller`, `--checkin` on `run wait`, `--report-file` on `run finish` (forwarded to `DesignReviewWorkflow.finish(report_file=...)`), and `--kind` on `status` and `close`.
- Implement `workflow_for(run_dir, poll_sec=5.0)`: reads `run_kind` from `run.json` (`"review"` when missing/unreadable) and returns `Runner(...)` for `"review"`, `DesignReviewWorkflow(...)` for `"design-review"`, `DelegateWorkflow(...)` for `"delegate"`. This preserves `mock.patch("herdr_review.cli.Runner")` in `test_cli.py` when `run.json` doesn't exist!
- In `cmd_close`: after resolving `run_dir`, check if `run_kind == "delegate"` and neither explicit path (`arg` not in `(None, "latest")`) nor `args.kind == "delegate"` was passed → raise `RunnerError("refusing to close a delegate run implicitly; pass --kind delegate or its run directory")`.
- In `cmd_status`: if `run_kind == "delegate"` and `phase == "delegated"`, call `DelegateWorkflow(run_dir).live_agent_view(agent_name, environ)` and overlay live state/reason/background on a deep copy for printing/JSON (never saving!). Format header/waiting messages per `run_kind`.
- Catch `DesignReviewError` and `DelegateError` in `main()` alongside `LaunchError` / `RunnerError`.

- [ ] **Step 4: Run full unit + bats test suite**

Run: `tests/run.sh`
Expected: PASS (all unit tests and all bats tests including `design_review.bats` and `delegate.bats` green).

- [ ] **Step 5: Commit**

```bash
git add herdr_review/cli.py tests/unit/test_cli.py tests/bats/design_review.bats tests/bats/delegate.bats
git commit -m "feat: wire design-review, delegate, and kind-aware status/close/run into CLI"
```

---

### Task 8: Skills, Plugin Manifests, Documentation, and Full Plugin Validation

**Files:**
- Create: `skills/design-review/SKILL.md`
- Create: `skills/delegate/SKILL.md`
- Modify: `skills/auto-decide/SKILL.md`
- Modify: `.claude-plugin/plugin.json`
- Modify: `.antigravity-plugin/plugin.json`
- Modify: `README.md`
- Modify: `tests/SMOKE.md`
- Modify: `tests/unit/test_plugin.py`

**Interfaces:**
- Consumes: CLI commands from Task 7 (`design-review`, `delegate`, `run caller`, `run reviews`, `run start-reviewers`, `run wait`, `run collect`, `run autodecide`, `run finish`, `status --kind`, `close --kind`).
- Produces:
  - `/herdr-review:design-review` skill (`skills/design-review/SKILL.md`, `< 24_000` bytes)
  - `/herdr-review:delegate` skill (`skills/delegate/SKILL.md`, `< 24_000` bytes)
  - Updated `/herdr-review:auto-decide` skill targeting `--kind review`
  - Updated plugin manifests, README, SMOKE checklist, and plugin contract tests.

- [ ] **Step 1: Write failing plugin & docs contract tests in `tests/unit/test_plugin.py`**

Update `EXPECTED_SKILLS = ["auto-decide", "delegate", "design-review", "review"]` and `comp.get("skills") == 4` in `AgyValidateTest`, and add tests:
- `test_design_review_skill_contract`: checks `ask_question`, `BypassSandbox`, `Available skills`, `realpath`, symlink handling, no `$HR`/`$()`/backticks/redirections, `--draft-file`/`--context-file`, `run caller`, `run reviews`, `run start-reviewers`, `--kind design-review`, `/herdr-review:auto-decide` in-session handling, `< 24_000` bytes.
- `test_delegate_skill_contract`: checks `ask_question`, `BypassSandbox`, `Available skills`, `realpath`, symlink handling, no `$HR`/`$()`/backticks/redirections, `subagent`/`native`, default-branch confirmation guard, `--context-file`, `--kind delegate`, agy no-`herdr agent prompt` safety guard, `< 24_000` bytes.
- `test_auto_decide_skill_targets_review_kind`: checks `status --kind review --json`.
- `test_readme_and_smoke_cover_design_review_and_delegate`: checks `/herdr-review:design-review`, `/herdr-review:delegate`, `--kind`, Codex/OpenCode skill symlinks, and new numbered items in `tests/SMOKE.md` covering `design-review`, non-git workspace + Codex onboarding, and `delegate` (`subagent`/`native`, missing-`superpowers` stop, preserved tab).

- [ ] **Step 2: Run plugin tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_plugin -v`
Expected: FAIL (missing `design-review` & `delegate` skills, outdated manifest/README/SMOKE).

- [ ] **Step 3: Create the two new skills and update `auto-decide`, manifests, `README.md`, and `tests/SMOKE.md`**

- Write `skills/design-review/SKILL.md` following Section 6.4 of the spec: compact (~6–8 KB), zero shell wrappers, file-based draft/context/multi-line notes, two-step prepare → `run caller` → follow caller guide.
- Write `skills/delegate/SKILL.md` following Section 7.4 of the spec: compact (~5–7 KB), zero shell wrappers, explicit profile + `subagent`/`native` selection, default-branch confirmation guard, file-based context summary, fire-and-forget summary.
- Update `skills/auto-decide/SKILL.md` Step 2 to `"<runner>" status --kind review --json`.
- Update `.claude-plugin/plugin.json` and `.antigravity-plugin/plugin.json` descriptions identically (keeping version `0.8.0` in sync with `herdr_review/__init__.py`), and set `.antigravity-plugin/plugin.json` `suggestedPrompts` to `["/herdr-review:review default", "/herdr-review:design-review", "/herdr-review:delegate"]`.
- Update `README.md` (install links for all 4 skills, Usage sections for `design-review` and `delegate`, CLI reference, non-git notes, troubleshooting) and `tests/SMOKE.md` (items 17–19: `design-review` parallel + draft + disputed triage, non-git workspace + Codex onboarding, `delegate` `subagent`/`native` + missing `superpowers` stop + tab preserved).

- [ ] **Step 4: Run complete test suite including `agy plugin validate --strict` and bats**

Run: `tests/run.sh`
Expected: PASS — every unit test (including `AgyValidateTest.test_agy_plugin_validate_strict_passes` with `skills: 4` and zero warnings/errors) and every bats test passes.

- [ ] **Step 5: Commit**

```bash
git add skills/ .claude-plugin/plugin.json .antigravity-plugin/plugin.json README.md tests/SMOKE.md tests/unit/test_plugin.py
git commit -m "feat: add design-review and delegate skills, manifests, and documentation"
```
