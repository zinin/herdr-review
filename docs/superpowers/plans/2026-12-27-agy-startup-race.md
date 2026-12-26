# `agy` Startup Race & False `working` Fix Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate the `agy` (Antigravity CLI) startup race and false `working` prompt confirmations across all launch and pool paths by gating startup on `agy`'s sensor state file, verifying post-prompt acceptance against new sensor transitions, guarding against duplicate prompts, and documenting role-accurate recovery.

**Architecture:** Extend `herdr_review/sensor.py` to record the impersonal `context_window` integer, add injectable `wait_for_state()` and `confirm_prompt()` helpers to `herdr_review/agy.py`, and integrate them uniformly into both `herdr_review/session.py` (`start_single_tab_agent`) and `herdr_review/pool.py` (`_start_agent`, `_send_agent_prompt`, `_apply_prompt_result`, `collect_reviewers`) plus `herdr_review/delegate.py` (`DelegateWorkflow._label` / `prompt`), `prompts/orchestrator.md`, `tests/fake-herdr/herdr`, and docs.

**Tech Stack:** Python 3.11+ (stdlib only, `unittest`), Bash + `bats` end-to-end tests with `tests/fake-herdr/herdr`.

**Spec:** `docs/superpowers/specs/2026-12-27-agy-startup-race-design.md`

## Global Constraints

- Standard library only in `herdr_review/sensor.py` and `herdr_review/agy.py` (no external Python packages).
- Public repository: never put real emails, private paths, or personal project names in code, tests, docs, or commits (use placeholders like `user@example.com`, `/repo`).
- Stage files strictly by explicit path (`git add <file> ...`); never run `git add -A` (`docs/session-transfer-*.md` and `.mcp.json` must remain untracked).
- Never touch `~/.claude/plugins/cache/...` or active runs under `~/.local/state/herdr-review/runs/`.
- Do not change behavior for non-`agy` agent kinds (`claude`, `codex`, `grok`, `gemini`, `opencode`).
- Do not change `herdr-review status` output format for `delegate` runs, and do not bump package version or `CHANGELOG.md` in this plan.
- Exact timing/state constants in `herdr_review/agy.py`: `READY_TIMEOUT_SEC = 30.0`, `READY_SUBSEQUENT_TIMEOUT_SEC = 10.0`, `READY_SETTLE_SEC = 10.0`, `READY_POLL_SEC = 0.25`, `READY_LIVENESS_SEC = 2.0`, `PROMPT_CONFIRM_SEC = 15.0`, `PROMPT_STALL_GRACE_SEC = 10.0`, `PROMPT_POLL_SEC = 0.25`, `STARTUP_STATES = frozenset({"authenticating", "initializing"})`.
- Exact error/reason strings: `AGY_CONFIRM_REASON = "agy waits for a confirmation"` (existing), `"agent exited before its interface was ready"`, `"agy entered error state after prompt"`, `"herdr reported working, but agy sensor stayed idle"`.
- Full test command: `tests/run.sh` (`tests/run.sh unit` and `tests/run.sh bats`).

## Review Focus

- `check_alive()` inside `wait_for_state()` blocks past `deadline` → must never call `sleep()` with a negative value (`ValueError`); must re-check `read_state()` and return `"ready"` or `"timeout"` (pinned in Task 1).
- Stale pre-prompt `"error"`, `"working"`, or pre-existing `tasks`/`subagents` on disk (including tab focus bumping `seq` while old `"error"` remains) → must never falsely fail immediately at `t = 0` or falsely upgrade a stalled prompt to `"working"` (pinned in Task 1 and Task 3).
- State file exists with `"context_window": 0` (login screen `hre2cx` or schema without `context_window_size`) → `wait_for_state()` caps settle wait at `10.0 s` (not `30.0 s`), returns `"ready"` (not `"timeout"`), and proceeds to `mcp_check()` so `agy-login` is refused without prompting (pinned in Task 1 and Task 2).
- Concurrent `run fail` arrives while `AgentPool._start_agent()` waits in `wait_for_state()` → `_start_agent()` reloads `status.json`, sees `TERMINAL_STATES`, and does not overwrite `"failed"` with `"idle"` or send a review prompt (pinned in Task 3).
- `run prompt` on an `agy` delegate (in `"delegated"` or `"aborted"` phase) → tab label stays `dl: <title>` (never `dl: <title> ⏳`), and reviving an `"aborted"` delegate into `"working"` transitions `phase` to `"delegated"` with `abort_reason = None` (pinned in Task 3 and Task 4).

---

### Task 1: Sensor `context_window` Extraction and `agy.py` Readiness & Confirmation Helpers

**Files:**
- Modify: `herdr_review/sensor.py:24-41`
- Modify: `herdr_review/agy.py:1-240`
- Test: `tests/unit/test_sensor.py`
- Test: `tests/unit/test_agy.py`

**Interfaces:**
- Consumes: `herdr_review/agy.py` existing `read_state(run_dir: Path, agent: str) -> dict | None`, `confirms(state: dict | None) -> bool`, `busy_line(state: dict) -> str | None`
- Produces:
  - `sensor.state_from_payload(text: str) -> dict | None` including `"context_window": int` (`_count(cw.get("context_window_size"))` when `data.get("context_window")` is a `dict`, else `0`).
  - `agy.READY_TIMEOUT_SEC = 30.0`, `agy.READY_SUBSEQUENT_TIMEOUT_SEC = 10.0`, `agy.READY_SETTLE_SEC = 10.0`, `agy.READY_POLL_SEC = 0.25`, `agy.READY_LIVENESS_SEC = 2.0`, `agy.PROMPT_CONFIRM_SEC = 15.0`, `agy.PROMPT_STALL_GRACE_SEC = 10.0`, `agy.PROMPT_POLL_SEC = 0.25`, `agy.STARTUP_STATES = frozenset({"authenticating", "initializing"})`.
  - `agy.ReadyResult(status: Literal["ready", "timeout", "exited"], state: dict | None = None)` (frozen dataclass).
  - `agy.PromptCheck(outcome: Literal["working", "confirm", "error", "stalled", "fallback"], state: dict | None = None)` (frozen dataclass).
  - `agy.wait_for_state(run_dir: Path, agent: str, *, check_alive: Callable[[], bool] | None = None, timeout_sec: float = READY_TIMEOUT_SEC, settle_sec: float = READY_SETTLE_SEC, poll_sec: float = READY_POLL_SEC, liveness_sec: float = READY_LIVENESS_SEC, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> ReadyResult`.
  - `agy.prompt_status(state: dict | None, *, before_state: dict | None = None) -> Literal["missing", "confirm", "working", "error", "idle"]`.
  - `agy.confirm_prompt(run_dir: Path, agent: str, *, herdr_ok: bool, before_state: dict | None = None, timeout_sec: float | None = None, poll_sec: float = PROMPT_POLL_SEC, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> PromptCheck`.

- [ ] **Step 1: Write failing tests in `tests/unit/test_sensor.py` and `tests/unit/test_agy.py`**

In `tests/unit/test_sensor.py`:
- Update `PAYLOAD` to include `"context_window": {"context_window_size": 1000000, "used_percentage": 5}` and `IDLE` to include `"context_window": 0`.
- Update `test_only_the_state_fields_are_stored` to assert `"context_window"` is in `set(data)` and equals `1000000` (while `used_percentage`, `email`, `plan_tier`, `quota` are NOT stored).
- Update `test_absent_and_odd_fields_count_as_nothing` with malformed `"context_window": {"context_window_size": -5}` and `"context_window": "bad"` asserting `data["context_window"] == 0`.

In `tests/unit/test_agy.py`, add test classes `WaitForStateTest` and `ConfirmPromptTest` using a local `FakeClock` (`t = 0.0`, `sleep(s)` advances `t += s` and asserts `s >= 0`!):
- `test_wait_for_state_returns_immediately_when_settled`: pre-written `{"agent_state": "idle", "context_window": 1000000, "confirm": False, "seq": 1}` → `ReadyResult("ready", ...)` with `clock.t == 0.0` and zero `check_alive` calls.
- `test_wait_for_state_waits_for_file_then_settle_after_startup_states_and_zero_context`: file absent until `t = 1.0`, writes `{"agent_state": "authenticating", "context_window": 0, "seq": 1}` at `1.0`, `{"agent_state": "idle", "context_window": 0, "seq": 2}` at `1.5`, `{"agent_state": "idle", "context_window": 1000000, "seq": 3}` at `2.25` → returns `ReadyResult("ready", ...)` at `t == 2.25`.
- `test_wait_for_state_accepts_legacy_fixture_without_context_window_key`: file `{"agent_state": "idle", "confirm": False}` (no `"context_window"` key) → returns `ReadyResult("ready", ...)` immediately at `t == 0.0`.
- `test_wait_for_state_returns_ready_immediately_when_confirm_true_even_with_zero_context`: `{"agent_state": "idle", "confirm": True, "context_window": 0}` → `ReadyResult("ready", ...)` at `t == 0.0`.
- `test_wait_for_state_caps_settle_wait_at_10s_and_returns_ready_not_timeout`: file appears at `t = 1.0` with `{"agent_state": "idle", "context_window": 0}` and never updates → returns `ReadyResult("ready", ...)` at `t == 11.0` (not `30.0`, not `"timeout"`).
- `test_wait_for_state_exits_early_via_check_alive_scheduled_after_liveness_sec`: `check_alive` returns `False` when called; verify first call happens at `t >= 2.0` (not `0.0`), returns `ReadyResult("exited", None)` at `t == 2.0`.
- `test_wait_for_state_does_not_sleep_negative_when_check_alive_crosses_deadline`: `check_alive` advances `clock.t` past `deadline` (e.g. `clock.t += 35.0`) and returns `True`; verify no `ValueError` and returns `ReadyResult("timeout", None)` (and when `check_alive` also writes a settled state file before returning `True`, returns `ReadyResult("ready", ...)`).
- `test_wait_for_state_returns_timeout_after_30s_when_file_never_appears`: `check_alive` always `True` → `ReadyResult("timeout", None)` at `t == 30.0`.
- `test_prompt_status_precedence_and_stale_snapshot_filtering`:
  - `confirm: True` with `agent_state: "tool_use"` and new `seq` → `"confirm"` (not `"working"`).
  - `authenticating` and `initializing` with new `seq` → `"idle"` (not `"working"`), while `agy.busy_line()` remains unchanged.
  - Same `seq` as `before_state` (even with `agent_state: "error"` or `"working"` or `tasks: 1`) → `"idle"`.
  - Without `seq`, equal dict to `before_state` → `"idle"`.
  - New `seq` with unchanged pre-existing `tasks: 1` and `agent_state: "idle"` → `"idle"`; new `seq` with `tasks` increasing `1 → 2` or `pending_input` increasing `0 → 1` → `"working"`.
  - New `seq` with `agent_state: "working"` / `"reviewing"` / `"tool_use"` → `"working"`.
- `test_confirm_prompt_returns_immediately_on_fresh_working_confirm_or_error`: `herdr_ok=True`, `before_state={"agent_state": "idle", "seq": 1}`, disk has `seq: 2` with `"working"`, `"confirm": True`, or `"error"` → returns corresponding `PromptCheck` at `clock.t == 0.0`.
- `test_confirm_prompt_ignores_stale_error_and_waits_for_working_or_stalls`: `before_state={"agent_state": "error", "seq": 5}`, disk keeps `{"agent_state": "error", "seq": 5}` (and also subtest where focus bumps to `seq: 6` with `"error"`), then transitions to `{"agent_state": "working", "seq": 7}` at `t = 1.0` → returns `PromptCheck("working", ...)` at `t == 1.0`; if `"error"` persists to `15.0`, returns `PromptCheck("stalled", ...)`.
- `test_confirm_prompt_stalls_after_15s_when_sensor_stays_idle_on_herdr_ok`: `herdr_ok=True`, state stays `idle` → `PromptCheck("stalled", ...)` at `t == 15.0`.
- `test_confirm_prompt_falls_back_when_state_file_disappears_on_herdr_ok`: `herdr_ok=True`, state file unlinked → `PromptCheck("fallback", None)` at `t == 15.0`.
- `test_confirm_prompt_upgrades_stall_on_delayed_working_at_6s`: `herdr_ok=False` (`agent_prompt_stalled`), state stays `idle` until `t = 6.0` then becomes `{"agent_state": "working", "seq": 2}` → returns `PromptCheck("working", ...)` at `t == 6.0`; when staying `idle`, returns `PromptCheck("stalled", ...)` at `t == 10.0`; with `timeout_sec=0.0` (for `timeout`), returns immediately at `t == 0.0`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_sensor tests.unit.test_agy -v`
Expected: FAIL (missing `"context_window"` key and missing `wait_for_state` / `prompt_status` / `confirm_prompt`).

- [ ] **Step 3: Implement `context_window` in `herdr_review/sensor.py` and helpers in `herdr_review/agy.py`**

- In `herdr_review/sensor.py:state_from_payload()`, extract `cw = data.get("context_window")` and add `"context_window": _count(cw.get("context_window_size")) if isinstance(cw, dict) else 0`.
- In `herdr_review/agy.py`, add the exact constants, `ReadyResult`, `PromptCheck`, `_is_settled_ready`, `wait_for_state`, `prompt_status`, and `confirm_prompt` matching the spec (§4.2) and the Interfaces block above. Keep `busy_line()` unchanged. Never pass a negative value to `sleep()`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.unit.test_sensor tests.unit.test_agy -v`
Expected: PASS (all tests green, runtime < 1 s).

- [ ] **Step 5: Commit**

```bash
git add herdr_review/sensor.py herdr_review/agy.py tests/unit/test_sensor.py tests/unit/test_agy.py
git commit -m "feat(agy): add sensor context_window and startup/prompt readiness helpers"
```

---

### Task 2: Single-Tab Start Path (`session.py`, `launch.py`, `delegate.py`, `cli.py`)

**Files:**
- Modify: `herdr_review/session.py:869-1022`
- Modify: `herdr_review/launch.py:124-136,374-392`
- Modify: `herdr_review/delegate.py:72-86,355-374`
- Modify: `herdr_review/cli.py:456-468,519-534`
- Test: `tests/unit/test_session.py`
- Test: `tests/unit/test_launch.py`
- Test: `tests/unit/test_delegate.py`

**Interfaces:**
- Consumes: Task 1 (`agy.READY_TIMEOUT_SEC`, `agy.READY_POLL_SEC`, `agy.PROMPT_POLL_SEC`, `agy.wait_for_state`, `agy.prompt_status`, `agy.confirm_prompt`, `agy.read_state`, `agy.confirms`)
- Produces:
  - `session.start_single_tab_agent(..., clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep, agy_poll_sec: float | None = None) -> tuple[str, str]`
  - `launch.launch(..., clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep, agy_poll_sec: float | None = None) -> dict`
  - `delegate.launch_delegate(..., clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep, agy_poll_sec: float | None = None) -> dict`
  - `cli.cmd_launch` and `cli.cmd_delegate` passing `agy_poll_sec = min(poll_sec_from(environ, agy.READY_POLL_SEC), agy.READY_POLL_SEC)` when `HERDR_REVIEW_POLL_SEC` is set (else `None`).

- [ ] **Step 1: Write failing tests in `tests/unit/test_session.py`, `tests/unit/test_launch.py`, and `tests/unit/test_delegate.py`**

First, add a small test helper (e.g. `FakeClock` / agy state writer callback on `FakeHerdr`) so every existing `kind="agy"` test in `test_session.py`, `test_launch.py`, and `test_delegate.py` passes an advancing `FakeClock` (and writes `"idle"` + `"working"` states where normal `agy` startup/prompt is expected), ensuring zero real sleeping.

Add new failing unit tests in `tests/unit/test_session.py`:
- `test_start_single_tab_agent_waits_for_agy_sensor_before_mcp_check_and_prompt`: `herdr.screens[name]` starts as bare shell line (`"user@host:~$ agy ...\n"`), switches to `AGY_LOGIN_METHOD` when `state.json` appears at `t = 2.0` (`context_window: 0`, capped at settle `10.0`) → verifies `mcp_check` runs *after* `wait_for_state`, catches `AGY_LOGIN_REFUSAL`, sends zero prompts, aborts run.
- `test_start_single_tab_agent_aborts_early_with_masked_screen_when_agy_exits_during_wait`: `herdr.agent_status[name] = ["gone"]`, `herdr.pane_screens["w1:p2"] = "fatal s3cret\n"`, `herdr.mask_values = ["s3cret"]` → raises `SessionError` containing `"agent exited before its interface was ready"` and `"***"`, NOT `"s3cret"`, at `clock.t == 2.0`, phase `"aborted"`.
- `test_start_single_tab_agent_masks_pane_read_on_agent_start_failure`: `herdr.start_errors[name] = ("agent_start_failed", "boom")`, `pane_screens["w1:p2"] = "TOKEN=s3cret\n"`, `herdr.mask_values = ["s3cret"]` → `SessionError` and `status.json["abort_reason"]` mask `"s3cret"`.
- `test_start_single_tab_agent_soft_fallback_when_agy_sensor_never_appears`: no state file ever created → logs `"no agy state file within 30s; going by herdr's status alone"`, runs `mcp_check` + `agent_prompt` once, succeeds at `clock.t == 30.0` without post-prompt wait.
- `test_start_single_tab_agent_catches_false_working_retries_once_and_succeeds`: `state.json` starts settled `"idle"` (`seq: 1`); first `agent_prompt` returns `r.ok=True` while sensor stays `"idle"` for 15 s → synthetic stall → checks screen (unchanged TUI) → retries once → sensor writes `{"agent_state": "working", "seq": 2}` → succeeds with 2 `agent_prompt` calls.
- `test_start_single_tab_agent_aborts_when_retry_also_stays_idle_or_opens_confirm`: (a) both attempts stay `"idle"` → aborts with `agy`-safe error (no `"herdr agent prompt"`); (b) retry opens `confirm: True` while stalling → aborts via `_refuse_into_dialog(..., retry=True)` (`"waits for a confirmation"`).
- `test_start_single_tab_agent_suppresses_double_prompt_when_sensor_turns_working_after_stall`: `agent_prompt` returns `agent_prompt_stalled`, sensor stays `"idle"` until `t = 6.0` then writes `{"agent_state": "working", "seq": 2}` (`dlw8h1` scenario) → succeeds with exactly 1 `agent_prompt` call (no retry).
- `test_start_single_tab_agent_rechecks_sensor_before_retry_after_mcp_check`: sensor stays `"idle"` through `confirm_prompt`, then turns `"working"` (`seq: 2`) during `mcp_check` → suppresses second `agent_prompt` and succeeds.
- `test_start_single_tab_agent_aborts_without_retry_on_fresh_agy_error`: sensor writes `{"agent_state": "error", "seq": 2}` after first prompt (`r.ok=True` and subtest `agent_prompt_stalled`) → aborts with `"agy entered error state after prompt"`, exactly 1 `agent_prompt` call.
- `test_start_single_tab_agent_accepts_confirm_after_ok_prompt_without_retry`: `r.ok=True` and sensor transitions to `{"agent_state": "tool_use", "confirm": True, "seq": 2}` → succeeds with 1 `agent_prompt` call and logs confirmation note.
- `test_start_single_tab_agent_verifies_sensor_appearing_during_agent_prompt_after_fallback`: no state file at `30.0 s` fallback, then `agent_prompt` writes `{"agent_state": "idle", "seq": 1}` while returning `r.ok=True` → `confirm_prompt` runs because post-prompt file exists and catches false `working`.

Add tests in `tests/unit/test_launch.py` and `tests/unit/test_delegate.py` verifying `clock`/`sleep`/`agy_poll_sec` forwarding for `agy` orchestrator and delegate (and confirming `HERDR_REVIEW_POLL_SEC` wiring in `cmd_launch`/`cmd_delegate`).

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_session tests.unit.test_launch tests.unit.test_delegate -v`
Expected: FAIL (unexpected kwargs `clock`/`sleep`/`agy_poll_sec` and missing wait/verification behavior).

- [ ] **Step 3: Implement single-tab readiness wait, verification, and forwarding**

- In `herdr_review/session.py`:
  - Add `clock: Callable[[], float] = time.monotonic`, `sleep: Callable[[float], None] = time.sleep`, `agy_poll_sec: float | None = None` to `start_single_tab_agent()`.
  - After `herdr.agent_start(...)` returns `r.ok`, if `spec["kind"] == "agy"`, run `agy.wait_for_state(...)` with `check_alive` checking `herdr.agent_get(spec["name"])` (returning `False` only on `not res.ok and res.error_code == "agent_not_found"`). Handle `"exited"` (masked `pane_read` + `SessionError`), `"timeout"` (log warning + soft fallback), and `"ready"`.
  - Mask `herdr.pane_read(pane_id)` with `herdr.mask(...)` in the adjacent `not r.ok` failure branch too.
  - Add private `_prompt_once_single_tab(...)` helper performing `before_state` capture, `herdr.agent_prompt(...)`, and `agy.confirm_prompt(...)` gated on `before_state is not None or agy.read_state(run_dir, spec["name"]) is not None`, mapping outcomes exactly per spec §4.3 (`timeout` uses `timeout_sec=0.0`).
  - Before sending the retry in `start_single_tab_agent()`, re-read sensor for `kind == "agy"`: upgrade to `HerdrResult(True, 0)` on `"working"`, call `_refuse_into_dialog(..., retry=True)` on `"confirm"`, abort on fresh `"error"`. Send retry via `_prompt_once_single_tab(...)`. If `not r.ok` after retry and `spec["kind"] == "agy"`, call `_refuse_into_dialog(..., retry=True)` before raising the `agy`-safe `SessionError`.
- In `herdr_review/launch.py` and `herdr_review/delegate.py`, accept and forward `clock`, `sleep`, and `agy_poll_sec` to `start_single_tab_agent()`.
- In `herdr_review/cli.py`, in `cmd_launch` and `cmd_delegate`, compute `agy_poll_sec = min(poll_sec_from(environ, agy.READY_POLL_SEC), agy.READY_POLL_SEC)` when `"HERDR_REVIEW_POLL_SEC" in environ` (else `None`) and pass it to `launch()` / `launch_delegate()`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.unit.test_session tests.unit.test_launch tests.unit.test_delegate -v`
Expected: PASS (all tests green, runtime < 2 s).

- [ ] **Step 5: Commit**

```bash
git add herdr_review/session.py herdr_review/launch.py herdr_review/delegate.py herdr_review/cli.py tests/unit/test_session.py tests/unit/test_launch.py tests/unit/test_delegate.py
git commit -m "fix(session): wait for agy sensor readiness and verify prompts on single-tab launches"
```

---

### Task 3: Pool Start, Prompt Verification, In-Place Retry, `DelegateWorkflow`, and Fixer Orchestrator Guidance

**Files:**
- Modify: `herdr_review/pool.py:692-885,1209-1275,1410-1460`
- Modify: `herdr_review/delegate.py:440-460,550-587`
- Modify: `prompts/orchestrator.md:83-105,145-160`
- Test: `tests/unit/test_runner_start.py`
- Test: `tests/unit/test_runner_wait.py`
- Test: `tests/unit/test_runner_collect.py`
- Test: `tests/unit/test_pool.py`
- Test: `tests/unit/test_delegate.py`
- Test: `tests/unit/test_design_review.py`
- Test: `tests/unit/test_prompts.py`

**Interfaces:**
- Consumes: Task 1 (`agy.READY_TIMEOUT_SEC`, `agy.READY_SUBSEQUENT_TIMEOUT_SEC`, `agy.READY_POLL_SEC`, `agy.PROMPT_POLL_SEC`, `agy.wait_for_state`, `agy.prompt_status`, `agy.confirm_prompt`)
- Produces:
  - `AgentPool._start_agent(self, name: str, spec: dict, pane: str, *, agy_ready_timeout_sec: float = agy.READY_TIMEOUT_SEC) -> bool`
  - `AgentPool._send_agent_prompt(self, name: str, text: str, *, timeout_ms: int = PROMPT_TIMEOUT_MS, allow_agy_retry: bool = True) -> HerdrResult` returning internal codes `"agy_confirm"` / `"agy_error"` (handled in dedicated `elif` branches in `_apply_prompt_result` before `else:`).
  - `DelegateWorkflow._label(self, name: str, state: str) -> str` returning `self._base_label(name)` for `state in ("starting", "working", "prompt_stalled")`.
  - `DelegateWorkflow.prompt(self, name: str, file: str | None = None, retry: bool = False) -> dict` transitioning `("aborted",)` → `"delegated"` (`abort_reason=None`) when the delegate moves to `"working"`.

- [ ] **Step 1: Write failing tests across pool, runner, delegate, and prompt test suites**

Update test fixtures first so existing `agy` pool tests have coherent `(clock, sleep)` and realistic default states:
- In `tests/unit/test_runner_start.py`: update `RunnerBase` to hold a coherent `self.clock = FakeClock()` (reuse/define `FakeClock`) and pass `clock=self.clock, sleep=self.clock.sleep` in `self.runner(run_dir)`; update `test_an_agy_reviewer_or_fixer_on_a_login_screen_fails_without_keys_or_prompt` and `test_an_agy_reviewer_waiting_for_a_confirmation_gets_no_review_prompt` to pass coherent `(clock, sleep)` and realistic sensor states (`write_agy_state(..., context_window=1000000)` / login `context_window=0`).
- In `tests/unit/test_runner_wait.py`: in `AgyWaitTest.setUp()`, simulate `agy` sensor transitioning `"idle"` → `"working"` during `start_reviewers()` so `self.clock.t` stays `0.0` and `agy_state_missing` is not set; in `test_without_a_state_file_herdr_judges_and_the_log_says_so_once`, unlink `agy.state_path(self.run_dir, self.n)` before calling `wait()`.
- In `tests/unit/test_runner_collect.py`: in `AgyPromptTest.setUp()` and `test_an_answered_dialog_leaves_no_reason_after_a_prompt`, simulate sensor transitioning to `"working"` (`seq` incremented) on `agent_prompt`.

Add new failing tests:
- `tests/unit/test_runner_start.py`:
  - `test_agy_reviewer_and_fixer_wait_for_sensor_before_mcp_check_and_prompt`: bare shell screen until `state.json` settles at `t = 2.0`, then login screen caught for reviewer and fixer.
  - `test_agy_reviewer_fails_early_when_exiting_during_readiness_wait`: `agent_status = ["gone"]` → `state == "failed"`, `"agent exited before its interface was ready"`, `last_screen` masked, at `t == 2.0`.
  - `test_agy_reviewer_preserves_concurrent_run_fail_during_readiness_wait`: `run fail` modifies `status.json` to `"failed"` while `wait_for_state` is running → `_start_agent` reloads `status.json`, returns `False`, keeps `"failed"`, sends no prompt.
  - `test_agy_sequential_reviewers_cap_timeout_to_10s_after_first_missing_sensor`: 2 `agy` reviewers with no sensor files → first waits `30 s`, second waits `10 s` (total `40 s`), both set `agy_state_missing = True` and log once.
  - `test_agy_false_working_retries_once_in_place_and_preserves_collect_retries`: first `agent_prompt` returns `r.ok=True` with sensor stuck `"idle"` for 15 s → retries once in place → sensor writes `"working"` (`seq: 2`) → `state == "working"`, `collect_retries == 0`, 2 `agent_prompt` calls.
  - `test_agy_false_working_twice_lands_in_prompt_stalled_with_prompted_true`: both attempts stay `"idle"` → `state == "prompt_stalled"`, `prompted == True`, `reason == "herdr reported working, but agy sensor stayed idle"`.
  - `test_agy_stall_upgraded_to_working_when_sensor_turns_working_at_6s`: `agent_prompt_stalled` + sensor turns `"working"` at `t = 6.0` → `state == "working"`, `prompted == True`, 1 `agent_prompt` call.
  - `test_agy_prompt_confirm_sets_blocked_with_prompted_true`: sensor writes `confirm: True` after prompt → `state == "blocked"`, `reason == "agy waits for a confirmation"`, `prompted == True`.
  - `test_agy_prompt_fresh_error_sets_failed_with_prompted_true_and_clean_reason`: sensor writes fresh `"error"` (`seq: 2`) → `state == "failed"`, `prompted == True`, `reason == "agy entered error state after prompt"` (no `"agy_error:"` prefix), `last_screen` saved.
  - `test_agy_recovery_prompt_clears_stale_reason_and_last_screen`: reviewer in `"prompt_stalled"` (or `"failed"` with `last_screen`) revived via `run prompt` into `"working"` → `reason is None` and `last_screen is None`.
- `tests/unit/test_runner_collect.py`:
  - `test_collect_records_failed_when_initial_agy_prompt_hits_error`: unprompted idle reviewer whose `_send_review_prompt` hits fresh `agy_error` → appears in `out["failed"]`, NOT in `out["pending"]`.
  - `test_collect_retry_ignores_stale_error_and_succeeds_when_sensor_turns_working`: reviewer with prior-turn `{"agent_state": "error", "seq": 5}` on disk is retried by `collect`; `agent_prompt` returns `r.ok=True`, sensor writes `{"agent_state": "working", "seq": 6}` at `t = 1.0` → `state == "working"` (NOT `failed`).
  - `test_fixer_run_prompt_retries_in_place_on_false_working`: `start_fixer()` + `run prompt hrtest-fixer --file ...` catches false `working`, retries once, confirms `"working"`.
- `tests/unit/test_delegate.py`:
  - `test_delegate_workflow_label_never_adds_hourglass_on_run_prompt`: calling `DelegateWorkflow.prompt()` into `"working"` or `"prompt_stalled"` keeps tab label `"dl: ..."` without `" ⏳"`.
  - `test_delegate_workflow_prompt_revives_aborted_run_to_delegated`: delegate run in `phase == "aborted"` with `abort_reason = "stalled"` → `DelegateWorkflow.prompt()` succeeds into `"working"` → `status.json` moves to `phase == "delegated"` and `abort_reason is None`.
- `tests/unit/test_prompts.py`:
  - Verify `orchestrator.md` Phases 4 & 5 mention checking `herdr agent read` when `run prompt {FIXER_NAME}` returns `prompt_stalled`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_runner_start tests.unit.test_runner_wait tests.unit.test_runner_collect tests.unit.test_pool tests.unit.test_delegate tests.unit.test_design_review tests.unit.test_prompts -v`
Expected: FAIL on the new assertions.

- [ ] **Step 3: Implement pool, delegate workflow, and orchestrator prompt changes**

- In `herdr_review/pool.py`:
  - Add helper `_agy_poll_sec(self) -> float`: `min(self.poll_sec, agy.READY_POLL_SEC) if self.poll_sec > 0 else agy.READY_POLL_SEC`.
  - Update `_start_agent(self, name, spec, pane, *, agy_ready_timeout_sec=agy.READY_TIMEOUT_SEC)` per spec §4.4: run `agy.wait_for_state(...)` before `mcp_check()` when `r.ok` and `spec["kind"] == "agy"`, call `self._reload()` and bail if `self.status.agent(name)["state"] in TERMINAL_STATES`, fail on `"exited"`, log + set `a["agy_state_missing"] = True` on `"timeout"`.
  - In `start_reviewers_pool()`, track `agy_timed_out = False` across the `for s in specs:` loop; pass `agy_ready_timeout_sec = agy.READY_SUBSEQUENT_TIMEOUT_SEC if agy_timed_out else agy.READY_TIMEOUT_SEC` and set `agy_timed_out = True` if `self.status.agent(s["name"]).get("agy_state_missing")` became `True` during `_start_agent`.
  - Implement `_send_agent_prompt(self, name, text, *, timeout_ms=PROMPT_TIMEOUT_MS, allow_agy_retry=True) -> HerdrResult` per spec §4.4 and route `_send_review_prompt`, `_prompt_current`, and `collect_reviewers` retry through it.
  - Update `_apply_prompt_result()`: clear `a["reason"] = None` (and `a["last_screen"] = None` when reviving from `TERMINAL_STATES`) on `r.ok`, and add explicit `elif code == "agy_confirm":` and `elif code == "agy_error":` branches BEFORE `else:` setting `a["prompted"] = True`.
  - In `collect_reviewers()`, after `self._send_review_prompt(n, generation=generation)` at line 1422, check `if self.status.agent(n)["state"] in TERMINAL_STATES:` and record `failed[n]` (otherwise `pending.append(n)`).
- In `herdr_review/delegate.py`:
  - Update `DelegateWorkflow._label()` so `role == "delegate"` returns `self._base_label(name)` for `state in ("starting", "working", "prompt_stalled")`, `f"{self._base_label(name)} ✓"` for `"done"`, and `super()._label(name, state)` otherwise.
  - Override `DelegateWorkflow.prompt(self, name, file=None, retry=False)`: call `out = super().prompt(name, file=file, retry=retry)`; if `out.get("state") == "working"` and `self.status.data.get("phase") == "aborted"`: call `self.status.transition_phase(("aborted",), "delegated", allowed_phases=self.spec.phases, fields={"abort_reason": None})`.
- In `prompts/orchestrator.md` (Phases 4 & 5): add a concise sentence right after `{RUNNER} run prompt {FIXER_NAME} --file ...` instructing the orchestrator that if `run prompt` returns `state: "prompt_stalled"`, read the fixer's screen (`herdr agent read {FIXER_NAME} --source visible --lines 80`) before waiting or retrying (without introducing any new `{PLACEHOLDER}` tokens).

- [ ] **Step 4: Run full unit test suite to verify everything passes fast**

Run: `tests/run.sh unit`
Expected: PASS (all unit tests green, total runtime well under 15 s).

- [ ] **Step 5: Commit**

```bash
git add herdr_review/pool.py herdr_review/delegate.py prompts/orchestrator.md tests/unit/test_runner_start.py tests/unit/test_runner_wait.py tests/unit/test_runner_collect.py tests/unit/test_pool.py tests/unit/test_delegate.py tests/unit/test_design_review.py tests/unit/test_prompts.py
git commit -m "fix(pool,delegate): guard agy startup and prompt delivery across reviewers, fixer, and delegate"
```

---

### Task 4: Bats Fake-Herdr Sensor Simulation, End-to-End Bats Tests, and Documentation

**Files:**
- Modify: `tests/fake-herdr/herdr:50-170`
- Modify: `tests/bats/run.bats:380-409`
- Modify: `tests/bats/delegate.bats`
- Modify: `README.md:153,325-367`
- Modify: `skills/delegate/SKILL.md:65-106`

**Interfaces:**
- Consumes: Tasks 1–3 (full CLI + sensor + `HERDR_REVIEW_POLL_SEC` support)
- Produces:
  - `tests/fake-herdr/herdr` tracking `state["started_agents"]` (`agent get` defaults to `"idle"` for started agents unless overridden in `scenario["agent_get"]`), and for `agent start --kind agy` with `--settings <path>` deriving `<agent>.state.json` and writing `{"agent_state": "idle", "confirm": False, "tasks": 0, "pending_input": 0, "subagents": 0, "context_window": 1000000, "seq": 0}` on start and `"agent_state": "working"` with an incremented small integer `"seq"` (`1`, `2`, …, strictly greater than the previous fake write so `prompt_status()` sees a new event while still far below real `sensor._started()` so real `herdr-review sensor` overwrites it) on successful `agent prompt` (overridable via `scenario["agy_sensor"]`: per-agent dict or `false` to simulate missing/custom sensor states, e.g. `{"start": "idle", "prompt": ["idle", "working"]}`).
  - Updated `README.md` and `skills/delegate/SKILL.md` matching spec §4.5.

- [ ] **Step 1: Write failing bats tests in `tests/bats/run.bats` and `tests/bats/delegate.bats`**

- In `tests/bats/run.bats`:
  - Keep existing `@test "run: an agy reviewer starts with session settings, and its dialog blocks it"` unchanged (verifies `"seq": 0` is cleanly overwritten by real `herdr-review sensor` and finishes fast).
  - Add `@test "run: an agy reviewer retries once on false working when sensor stays idle"`: configure `FAKE_HERDR_SCENARIO` with `agy_sensor` keeping `"idle"` on the first `agent prompt` and switching to `"working"` on the second `agent prompt`, and set a small `HERDR_REVIEW_POLL_SEC=0.01` → wait: `confirm_prompt` waits `15 s` in real time unless `bats` tests fast path OR uses a scenario where `agent_prompt` stalls on first attempt and works on second, OR verifies `agy` startup + `agent_prompt_stalled` upgraded to `working`!
  - Let's make the bats tests fast (< 3 s each!) by testing:
    1. Existing `tests/bats/run.bats` agy test (full `launch` + `start-reviewers` + real `herdr-review sensor` + `wait`).
    2. In `tests/bats/run.bats`: `@test "run: an agy reviewer skips duplicate prompt when sensor reports working after stall"` (`agent_prompt` returns `agent_prompt_stalled` while `agy_sensor` writes `"working"` on `agent_prompt` → `start-reviewers` marks reviewer `working` with only 1 `agent prompt` call in `$FAKE_HERDR_LOG`, runtime < 1 s!).
    3. In `tests/bats/delegate.bats`: `@test "delegate: agy launch starts cleanly with sensor and run prompt keeps label without hourglass"` (launches `agy` delegate with `fake-herdr`, confirms `phase: delegated`, verifies `run prompt <agent> --run <run_dir>` keeps tab label without ` ⏳` and refuses when sensor has `confirm: true`, runtime < 1 s!).

- [ ] **Step 2: Run bats to see the new tests fail (and check existing `run.bats` before `fake-herdr` update)**

Run: `bats tests/bats/run.bats tests/bats/delegate.bats`
Expected: FAIL on the new tests (and/or slow/failing agy test before `fake-herdr` writes state files).

- [ ] **Step 3: Update `tests/fake-herdr/herdr`, `README.md`, and `skills/delegate/SKILL.md`**

- In `tests/fake-herdr/herdr`:
  - Track `started = state.setdefault("started_agents", {})` (mapping `name -> {"kind": kind, "state_file": ..., "seq": 0}`).
  - On `agent start <name> --kind <kind> ...`: if no error, record `started[name]`. If `kind == "agy"` and `"--settings"` is in `argv`, compute `state_file = settings_path` replacing `.settings.json` with `.state.json`. Consult `cfg = lookup(scenario.get("agy_sensor"), name)`: unless `cfg is False`, write initial JSON (`"agent_state": "idle"`, `"confirm": False`, `"tasks": 0`, `"pending_input": 0`, `"subagents": 0`, `"context_window": 1000000`, `"seq": 0` merged with `cfg.get("start")` if dict).
  - On `agent prompt <name> ...`: if `name` is in `started` with a `state_file`, consult `cfg = lookup(scenario.get("agy_sensor"), name)`: increment `started[name]["seq"]` (e.g. `1`, `2`, ...) and write updated state on `r.ok` (or when `cfg` specifies `"prompt"` even on error — default `"agent_state": "working"` on `ok`, or next entry from `cfg["prompt"]` list/dict, preserving `"seq"` increment so `prompt_status()` sees a new event while real `sensor._started()` still wins).
  - On `agent get <name>`: if `scenario["agent_get"]` has no entry for `name`, check `if name in state.get("started_agents", {}): return ok({"type": "agent_info", "agent": {"name": name, "agent_status": "idle", "launch_pending": None}})`, otherwise return `agent_not_found`.
- In `README.md`:
  - Update **Antigravity CLI** paragraph (around line 153) with the 30 s readiness wait / 10 s settle cap (`context_window` + startup states), soft fallback warning in `runner.log`, and post-prompt sensor confirmation (catching false `working`, suppressing duplicate prompts, single safe retry).
  - Update **Troubleshooting** (around line 325) with role-accurate `agy` recovery guidance: delegate (`delegated`, read tab first, `run prompt` only when transcript is empty, dialog safety requires readable sensor file; `aborted` → close and relaunch), orchestrator (no `run prompt` — type by hand only if idle with no dialog, or close and relaunch), reviewers/fixer (`run prompt`, with `--file` for fixer).
- In `skills/delegate/SKILL.md`:
  - Update Section 6 timing note (`"typically takes 15–60 s"` → add note that an `agy` agent may take longer if slow to start or retrying once).
  - Update Section 7 (**Later**) with `<runner> run prompt "<name>" --run "<run_dir>"`, explicitly instructing to inspect the tab with `herdr agent read` first and run it only if the delegate sits idle on an empty transcript (noting that for `agy` it checks the sensor and sends nothing while a readable sensor file reports a confirmation dialog, unlike raw `herdr agent prompt`).

- [ ] **Step 4: Run full test suite (unit + bats)**

Run: `tests/run.sh`
Expected: PASS (100% unit tests + 100% bats tests green, fast execution).

- [ ] **Step 5: Commit**

```bash
git add tests/fake-herdr/herdr tests/bats/run.bats tests/bats/delegate.bats README.md skills/delegate/SKILL.md
git commit -m "test,docs: simulate agy sensor in fake-herdr and document startup readiness and recovery"
```
