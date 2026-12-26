# Design: Fix `agy` Startup Race & False `working` Prompt Confirmation

**Date:** 2026-12-27  
**Branch:** `fix/agy-startup-race`  
**Target:** `herdr-review` (`herdr_review/agy.py`, `herdr_review/session.py`, `herdr_review/pool.py`, `herdr_review/launch.py`, `herdr_review/delegate.py`, docs, tests)

---

## 1. Problem & Intent

When `herdr-review` launches an `agy` (Antigravity CLI) agent, `herdr agent start` returns `rc=0` (`agent_status: "idle"`, `interactive_ready: true`) as soon as the `agy` process is running via `default_known_agent_idle_fallback`, before `agy` has drawn its TUI or armed its input handler. On slower starts (up to ~9.7 s observed), this causes a startup race:

1. `mcp_check()` reads the bare shell command line instead of `agy`'s TUI, silently bypassing trust and login screen refusals.
2. `herdr agent prompt` types the initial prompt too early: part of the text is echoed above the banner or stuck unsubmitted in the input box and never executed.
3. `herdr` can return a false `working` (`rc=0`) while `agy` is still drawing its startup UI. For fire-and-forget launches (`delegate` and `launch` orchestrator), `herdr-review` exits `0` and reports success while the agent sits permanently idle.
4. When `herdr` instead returns `agent_prompt_stalled`, `before_screen` was the bare command line, so `screen_changed_materially()` sees the TUI itself as an unexpected change and refuses the safe retry.
5. Conversely, even when the TUI is already drawn, `herdr` can occasionally return `agent_prompt_stalled` while `agy` actually accepted the prompt and started working; blindly retrying then queues a duplicate prompt via `pending_input`.

**Goal:** Ensure `herdr-review` waits for `agy`'s own readiness signal (the status-line sensor state file) before dialog inspection and prompting across every `agy` launch path, verifies prompt acceptance against the sensor when available, guards against duplicate prompts, and documents safe manual recovery for delegated runs.

## 2. Scope, Non-Goals, and Anti-Goals

- **In scope:**
  - Pre-prompt readiness wait via `<run_dir>/agy/<agent>.state.json` on both start paths (`start_single_tab_agent` for delegate/orchestrator and `AgentPool._start_agent` for reviewers/fixer).
  - Post-prompt verification via the sensor and double-prompt guard on `start_single_tab_agent` and `AgentPool` prompt paths (`_send_review_prompt`, `prompt`, `collect_reviewers`).
  - Injectable `clock` and `sleep` on `start_single_tab_agent`, `launch`, and `launch_delegate` so unit tests run deterministically without real waiting.
  - Documentation updates in `README.md` and `skills/delegate/SKILL.md`.
  - Unit tests and bats tests covering all race, fallback, confirmation, error, and double-prompt scenarios.
- **Non-goals:**
  - Changing `herdr-review status` output for `delegate` runs (`cmd_status` already overlays live state via `live_agent_view` and shows `idle` directly).
  - Modifying `herdr`'s own detection rules or filing an upstream issue.
  - Changing behavior for non-`agy` agent kinds (`claude`, `codex`, `grok`, `gemini`, `opencode`).
  - Release / version bump (handled separately only when requested).
- **Anti-goals:**
  - Blocking all `agy` launches permanently if a future `agy` release breaks `statusLine` (mitigated by soft fallback after the readiness deadline).
  - Sending a duplicate prompt into an already-working or confirmation-blocked `agy` session.
  - Adding latency to healthy launches where `agy` is already ready or already `working` when checked.

## 3. Approaches Considered

| Approach | Description | Trade-offs |
|---|---|---|
| **A (Selected)** | Shared pre-prompt readiness wait (`wait_for_state`) **and** shared post-prompt verification + double-prompt guard (`verify_prompt_result`) in `agy.py`, used by both `session.py` (`start_single_tab_agent`) and `pool.py` (`_start_agent`, `_send_review_prompt`, `prompt`, `collect_reviewers`). | Uniform protection across delegate, orchestrator, reviewers, fixer, and manual `run prompt`; zero latency overhead on real starts; avoids burning `collect`'s sole retry on false `working`. Slightly larger diff and test surface in `pool.py`. |
| **B** | Pre-prompt wait in both paths, post-prompt verification only in `start_single_tab_agent`. | Smaller `pool.py` diff, but leaves fixer (`run prompt <fixer>`), manual delegate recovery (`run prompt <delegate>`), and reviewers without post-prompt verification or double-prompt protection. |
| **C** | Pre-prompt wait + `agent_prompt_stalled` double-prompt guard only; no post-prompt check on `herdr` `working`. | Simplest code, but no defense in depth if `agy` shows a spinner after its first sensor run (false `working` could still leave a delegate idle with `exit 0`). |

**Why Approach A:** Connecting the shared verification helper to `pool.py` is small (all three pool prompt sites can share one submission wrapper), adds 0 ms when `agy` transitions promptly to `working`, and closes the gap for fixers and manual `run prompt` calls as well as fire-and-forget launches.

## 4. Detailed Design

### 4.1. Shared Helpers in `herdr_review/agy.py`

Add constants and two pure/injectable helpers to `herdr_review/agy.py`:

- Constants:
  - `READY_TIMEOUT_SEC = 30.0` — max wait for initial `<agent>.state.json` after `agent start`.
  - `READY_POLL_SEC = 0.25` — local filesystem polling interval while waiting for startup.
  - `READY_LIVENESS_SEC = 2.0` — interval between `herdr agent get` liveness checks while waiting.
  - `PROMPT_CONFIRM_SEC = 5.0` — max wait for sensor state to leave `idle` after `herdr agent prompt` returns `rc=0`.
  - `PROMPT_POLL_SEC = 0.25` — local filesystem polling interval for prompt confirmation.
- `ReadyResult(status: Literal["ready", "timeout", "exited"], state: dict | None = None)`
- `wait_for_state(run_dir, agent, *, check_alive=None, timeout_sec=READY_TIMEOUT_SEC, poll_sec=READY_POLL_SEC, liveness_sec=READY_LIVENESS_SEC, clock=time.monotonic, sleep=time.sleep) -> ReadyResult`:
  1. Immediately check `read_state(run_dir, agent)`. If present, return `ReadyResult("ready", state)` with zero sleeps.
  2. Loop until `clock() >= deadline`:
     - Every `liveness_sec`, if `check_alive` is given and returns `False` (meaning `herdr agent get` returned `agent_not_found`), re-check `read_state` once (in case the file appeared concurrently); if still missing, return `ReadyResult("exited", None)` so a crashed `agy` fails fast instead of waiting 30 s. Transient `herdr` errors do not return `False`.
     - Sleep `min(poll_sec, deadline - clock())` and re-check `read_state(run_dir, agent)`.
  3. On deadline expiration without a readable state file, return `ReadyResult("timeout", None)`.
- `prompt_status(state: dict | None) -> Literal["missing", "confirm", "working", "error", "idle"]`:
  - Checks precedence in strict order (matching `pool.py:_observe`):
    1. `state is None` → `"missing"`
    2. `confirms(state)` → `"confirm"` (checked before `busy_line` because `agy` reports `agent_state: "tool_use"` alongside `confirm: true`)
    3. `busy_line(state) is not None` → `"working"`
    4. `state.get("agent_state") == "error"` → `"error"`
    5. Otherwise → `"idle"`
- `PromptCheck(outcome: Literal["working", "confirm", "error", "stalled", "fallback"], state: dict | None = None)`
- `confirm_prompt(run_dir, agent, *, herdr_ok: bool, timeout_sec=PROMPT_CONFIRM_SEC, poll_sec=PROMPT_POLL_SEC, clock=time.monotonic, sleep=time.sleep) -> PromptCheck`:
  - **When `herdr_ok` is `True`** (`herdr` reported `working`):
    - Immediately inspect `prompt_status(read_state(run_dir, agent))`.
    - Return immediately on `"working"`, `"confirm"`, or `"error"` (0 ms overhead on healthy starts).
    - While `"idle"` or `"missing"`, poll every `poll_sec` up to `timeout_sec`.
    - At deadline: if last status was `"missing"` (state file disappeared mid-prompt), return `PromptCheck("fallback", None)`; if `"idle"`, return `PromptCheck("stalled", state)`.
  - **When `herdr_ok` is `False`** (`herdr` reported `agent_prompt_stalled` or `timeout`):
    - Inspect `prompt_status(read_state(run_dir, agent))` once (no polling wait: `herdr` already waited at least 5 s).
    - `"working"` → `PromptCheck("working", state)` (agent already accepted the prompt; suppress duplicate retry).
    - `"confirm"` → `PromptCheck("confirm", state)`.
    - `"error"` → `PromptCheck("error", state)`.
    - `"idle"` or `"missing"` → `PromptCheck("stalled", state)`.

### 4.2. Single-Tab Start Path (`herdr_review/session.py`, `launch.py`, `delegate.py`)

In `start_single_tab_agent()`:
- Add optional keyword arguments `clock: Callable[[], float] = time.monotonic` and `sleep: Callable[[float], None] = time.sleep` (also accept and forward them in `launch()` and `launch_delegate()`).
- **Pre-prompt readiness (after `herdr.agent_start` returns `r.ok`, before `mcp_check`):**
  - If `spec["kind"] == "agy"`:
    - Call `agy.wait_for_state(run_dir, spec["name"], check_alive=..., clock=clock, sleep=sleep)` where `check_alive` calls `herdr.agent_get(spec["name"])` and returns `False` only on `error_code == "agent_not_found"`.
    - `"exited"` → read `pane_read(pane_id)` and raise `SessionError` (`failed to start: agent exited before its interface was ready`), aborting the run cleanly and leaving the tab open.
    - `"timeout"` → log `f"{spec['name']}: no agy state file within {int(agy.READY_TIMEOUT_SEC)}s; going by herdr's status alone"` and proceed to `mcp_check()` (soft fallback).
    - `"ready"` → proceed to `mcp_check()` (which now reads the real TUI, catching `agy-trust` and `agy-login`, and captures a real `before_screen`).
  - If `agent_start` returned `agent_not_ready`, keep existing `resolve_startup_dialog` path (screen already shows a startup blocker).
- **Prompt submission and post-prompt verification:**
  - Extract a small helper inside `session.py` for one prompt attempt on `spec`:
    1. Check `had_sensor = spec["kind"] == "agy" and agy.read_state(run_dir, spec["name"]) is not None`.
    2. Call `r = herdr.agent_prompt(spec["name"], prompt_text, until="working", timeout_ms=timeout_ms)`.
    3. If `spec["kind"] == "agy"` and `had_sensor` and (`r.ok` or `r.error_code in ("agent_prompt_stalled", "timeout")`):
       - Call `check = agy.confirm_prompt(run_dir, spec["name"], herdr_ok=r.ok, clock=clock, sleep=sleep)`.
       - `r.ok`:
         - `"working"` or `"fallback"` → keep `r` as `ok` (log on `"fallback"`).
         - `"confirm"` → log that prompt was accepted and agy waits for confirmation in tab; keep `r` as `ok` (prompt was delivered; do not retry or falsely abort a running session).
         - `"error"` → replace `r` with `HerdrResult(False, 1, error_code="agy_error", message="agy entered error state after prompt")`.
         - `"stalled"` → log false `working`; replace `r` with `HerdrResult(False, 1, error_code="agent_prompt_stalled", message="herdr reported working, but agy sensor stayed idle")`.
       - `not r.ok` (`agent_prompt_stalled` / `timeout`):
         - `"working"` → log that sensor already reports work (`busy_line`); replace `r` with `HerdrResult(True, 0)` (no retry, no double prompt).
         - `"error"` → replace `r` with `HerdrResult(False, 1, error_code="agy_error", message="agy entered error state after prompt")` (no retry).
         - `"confirm"` or `"stalled"` → keep `r` as `agent_prompt_stalled` / `timeout` (existing `_refuse_into_dialog(..., retry=True)` refuses retry on `"confirm"` with the existing message; `"stalled"` proceeds to `mcp_check` + `screen_changed_materially` + single retry).
  - Run the same prompt+verify helper on the single retry attempt.
  - If still `not r.ok` and `spec["kind"] == "agy"`, raise the existing `agy`-safe `SessionError` (no `herdr agent prompt` command printed; `error_code` and `message` clearly describe either `agy_error` or sensor-stalled `agent_prompt_stalled`).

### 4.3. Pool Start & Prompt Paths (`herdr_review/pool.py`)

- **Pre-prompt readiness in `AgentPool._start_agent()`:**
  - When `r.ok` and `spec["kind"] == "agy"` (before `mcp_check`):
    - Call `agy.wait_for_state(self.run_dir, name, check_alive=..., clock=self.clock, sleep=self.sleep)`.
    - Re-check `self._start_current(name, generation)` after waiting.
    - `"exited"` → `return self._set_state(name, "failed", reason="agent exited before its interface was ready", last_screen=self._pane_screen(pane), generation=generation)`.
    - `"timeout"` → log `f"{name}: no agy state file within {int(agy.READY_TIMEOUT_SEC)}s; going by herdr's status alone"`, set `a["agy_state_missing"] = True`, mark/save, and continue to `mcp_check()`.
    - `"ready"` → continue to `mcp_check()`.
  - Because `Runner.start_fixer()` calls `_start_agent()`, fixers get the readiness wait automatically before the orchestrator calls `run prompt`.
- **Post-prompt verification in `AgentPool`:**
  - Add a shared helper `_send_agent_prompt(self, name: str, text: str, *, timeout_ms: int = PROMPT_TIMEOUT_MS) -> tuple[HerdrResult, bool]` (or return an adjusted `HerdrResult`, using a distinct internal marker/error code or `(result, confirmed_dialog)` tuple) called from all three prompt sites:
    1. `_send_review_prompt`
    2. `_prompt_current` (`run prompt`)
    3. `collect_reviewers` retry
  - When `a.get("kind") == "agy"` and `agy.read_state(self.run_dir, name) is not None` before prompting:
    - Run `agy.confirm_prompt(self.run_dir, name, herdr_ok=r.ok, clock=self.clock, sleep=self.sleep)` whenever `r.ok` or `r.error_code in ("agent_prompt_stalled", "timeout")`.
    - `"working"` (even when `herdr` stalled) → `HerdrResult(True, 0)` (log when upgraded from stall) → `_apply_prompt_result` sets `prompted = True`, `state = "working"`.
    - `"confirm"` (from either `r.ok` or stall) → `_apply_prompt_result` sets `prompted = True` and `state = "blocked"`, `reason = AGY_CONFIRM_REASON`.
    - `"error"` → `_apply_prompt_result` sets `prompted = True` and `state = "failed"` with `reason = "agy entered error state after prompt"` and `last_screen` (plus `_stop_queue_holder`).
    - `"stalled"` (false `working` from `herdr`) → `HerdrResult(False, 1, error_code="agent_prompt_stalled", message="herdr reported working, but agy sensor stayed idle")` → `_apply_prompt_result` sets `prompted = True`, `state = "prompt_stalled"`.
    - `"fallback"` → log and keep `r` as `ok`.

### 4.4. Documentation

- **`README.md`:**
  - In **Antigravity CLI**, note that `herdr-review` waits up to 30 s for the sensor's state file after `agent start` before inspecting for dialogs and sending the initial prompt (falling back with a `runner.log` warning if the file never appears), and confirms prompt delivery via the sensor when available (catching false `working` and avoiding duplicate prompts when `agy` is already working).
  - In **Troubleshooting**, add a concise bullet for an `agy` agent whose initial prompt did not start or sits idle, noting `<runner> run prompt <agent> --run <run_dir>` as the dialog-safe recovery command (and never raw `herdr agent prompt`).
- **`skills/delegate/SKILL.md`:**
  - In **Section 7 (Later)**, document `<runner> run prompt "<name>" --run "<run_dir>"` for re-sending the handoff prompt if a delegated agent sits idle without starting (explaining that for `agy` it checks the sensor first and sends nothing while a confirmation dialog is open, unlike `herdr agent prompt`).

### 4.5. Testing Strategy

- **Unit tests (`tests/unit/`):**
  - `test_agy.py`: direct tests for `wait_for_state` (already present, delayed appearance, exited early via `check_alive`, transient error ignored during liveness check, timeout) and `prompt_status` / `confirm_prompt` (`working`, `confirm` taking precedence over `tool_use`, `error`, `stalled`, `fallback`, stall upgraded to `working`).
  - `test_session.py`, `test_launch.py`, `test_delegate.py`: delayed sensor readiness before `mcp_check` (proving login/trust screen appearing after startup wait is caught and `before_screen` is the real TUI), timeout soft fallback, early exit abort, false `working` triggering safe retry and aborting if retry also stays `idle`, `dlw8h1` no-double-prompt when sensor reports `working` on `agent_prompt_stalled`, `agy_error` abort without retry, `confirm` after `r.ok` accepted without retry.
  - `test_runner_start.py`, `test_runner_collect.py`: reviewer and fixer readiness wait, early exit failure, timeout fallback logging once (`agy_state_missing`), false `working` becoming `prompt_stalled` immediately, stall upgraded to `working` on busy sensor, `confirm` becoming `blocked` with `prompted=True`, `run prompt` on fixer/delegate verifying via sensor.
  - Existing unit tests that start `kind="agy"` without writing a state file or with `sleep=lambda s: None` and default `time.monotonic`: update to provide coherent `(clock, sleep)` or write realistic sensor states so the full suite remains fast and deterministic.
- **Bats tests (`tests/fake-herdr/herdr`, `tests/bats/run.bats`, `tests/bats/delegate.bats`):**
  - Update `tests/fake-herdr/herdr` so `agent start` records started agents (default `agent get` returns `idle` instead of `agent_not_found`) and supports optional sensor-state simulation (writing `"seq": 0` so real `herdr-review sensor` calls overwrite it cleanly).
  - Verify existing `tests/bats/run.bats` `agy` test passes fast and add end-to-end bats coverage for `agy` startup wait and false `working` recovery.
- **Privacy & cleanliness:** Use placeholder emails and paths in all tests and docs. Stage files strictly by explicit path (`docs/session-transfer-*.md` and `.mcp.json` remain untracked). Remove `docs/superpowers/` before any PR.

## 5. Open Decisions Left to Implementation / Builder

- Exact wording of log lines (consistent with existing `runner.log` style in `pool.py` and `session.py`).
- Exact helper placement/naming inside `session.py` and `pool.py` (private helpers for single-attempt prompt verification and liveness callbacks).
