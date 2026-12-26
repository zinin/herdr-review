# Design: Fix `agy` Startup Race & False `working` Prompt Confirmation

**Date:** 2026-12-27  
**Branch:** `fix/agy-startup-race`  
**Target:** `herdr-review` (`herdr_review/sensor.py`, `herdr_review/agy.py`, `herdr_review/session.py`, `herdr_review/pool.py`, `herdr_review/launch.py`, `herdr_review/delegate.py`, `herdr_review/cli.py`, `prompts/orchestrator.md`, docs, tests)

---

## 1. Problem & Intent

When `herdr-review` launches an `agy` (Antigravity CLI) agent, `herdr agent start` returns `rc=0` (`agent_status: "idle"`, `interactive_ready: true`) as soon as the `agy` process is running via `default_known_agent_idle_fallback`, before `agy` has drawn its TUI or finished initial account/model setup. On slower starts (up to ~9.7 s observed), this causes a startup race:

1. `mcp_check()` reads the bare shell command line (or an unsettled pre-refresh TUI) instead of `agy`'s settled TUI, bypassing trust and login screen refusals.
2. `herdr agent prompt` types the initial prompt too early: part of the text is echoed above the banner or stuck unsubmitted in the input box and never executed.
3. `herdr` can return a false `working` (`rc=0`) while `agy` is still starting up. For fire-and-forget launches (`delegate` and `launch` orchestrator), `herdr-review` exits `0` and reports success while the agent sits permanently idle. For fixers, a false `working` followed by `idle` with `prompted=True` stamps `" ✓"` on the fixer tab even though the task never ran.
4. When `herdr` instead returns `agent_prompt_stalled`, `before_screen` was captured on the bare command line (or before `agy` 1.6.x's 5-line account/model banner repaint), so `screen_changed_materially()` sees the normal TUI draw/repaint as an unexpected change and refuses the safe retry.
5. Conversely, even when the TUI is drawn, `herdr` can return `agent_prompt_stalled` at 5 s while `agy` accepted the prompt and is slow to start its turn; blindly retrying then queues a duplicate prompt via `pending_input`.

**Goal:** Wait for `agy`'s own sensor readiness signal (including completed startup initialization) before dialog inspection and prompting across every `agy` launch path, verify prompt acceptance against *new* sensor transitions (not stale pre-prompt snapshots), guard against duplicate prompts, handle retries uniformly across single-tab and pool paths, and document role-accurate recovery commands.

## 2. Scope, Non-Goals, and Anti-Goals

- **In scope:**
  - Sensor extension in `herdr_review/sensor.py`: store impersonal integer `context_window` (`context_window.context_window_size`) alongside existing fields (zero PII/quota).
  - Pre-prompt readiness wait (`wait_for_state`) on both start paths (`start_single_tab_agent` for delegate/orchestrator and `AgentPool._start_agent` for reviewers/fixer), with soft fallback on deadline and sequential timeout capping in multi-reviewer pools.
  - Post-prompt verification (`confirm_prompt`), double-prompt guard, and single safe retry on `start_single_tab_agent` and `AgentPool` prompt paths (`_send_review_prompt`, `prompt`, `collect_reviewers`), plus fixer `prompt_stalled` guidance in `prompts/orchestrator.md`.
  - Injectable `clock` and `sleep` on `start_single_tab_agent`, `launch`, and `launch_delegate`, and honoring `HERDR_REVIEW_POLL_SEC` for `agy` polling intervals.
  - Delegate tab-label and `aborted` revival safety in `herdr_review/delegate.py`, plus masked `pane_read` diagnostics in `herdr_review/session.py`.
  - Documentation updates in `README.md` and `skills/delegate/SKILL.md`.
  - Unit tests and bats tests covering all race, fallback, confirmation, stale-state, error, and double-prompt scenarios.
- **Non-goals:**
  - Changing `herdr-review status` output for `delegate` runs (`cmd_status` already overlays live state via `live_agent_view` and shows `idle` directly).
  - Modifying `herdr`'s own detection rules or filing an upstream issue.
  - Changing behavior for non-`agy` agent kinds (`claude`, `codex`, `grok`, `gemini`, `opencode`).
  - Release / version bump (handled separately only when requested).
- **Anti-goals:**
  - Blocking all `agy` launches permanently if a future `agy` release breaks `statusLine` or drops `context_window_size` (mitigated by soft fallback after the 30 s readiness deadline and a 10 s settle cap once the file exists).
  - Sending a duplicate prompt into an already-working or confirmation-blocked `agy` session.
  - Adding latency to healthy launches where `agy` is already settled or already `working` when checked.

## 3. Approaches Considered

| Approach | Description | Trade-offs |
|---|---|---|
| **A (Selected)** | Shared pre-prompt readiness wait (`wait_for_state`) **and** shared post-prompt verification + double-prompt guard (`confirm_prompt`) in `agy.py`, used by both `session.py` (`start_single_tab_agent`) and `pool.py` (`_start_agent`, `_send_review_prompt`, `prompt`, `collect_reviewers`), with one safe in-place retry inside `pool.py:_send_agent_prompt` matching `session.py`. | Uniform protection across delegate, orchestrator, reviewers, fixer, and manual `run prompt`; zero latency overhead on settled starts; saves reviewers' `collect_retries` budget and closes the fixer `" ✓"` false-completion hole. Slightly larger diff and test surface in `pool.py` and `prompts/orchestrator.md`. |
| **B** | Pre-prompt wait in both paths, post-prompt verification only in `start_single_tab_agent`. | Smaller `pool.py` diff, but leaves fixer (`run prompt <fixer>`), manual delegate recovery (`run prompt <delegate>`), and reviewers without post-prompt verification or double-prompt protection. |
| **C** | Pre-prompt wait + `agent_prompt_stalled` double-prompt guard only; no post-prompt check on `herdr` `working`. | Simplest code, but no defense in depth if `agy` shows a spinner after startup initialization (false `working` could still leave a delegate idle with `exit 0`). |

**Why Approach A:** Connecting the shared verification helper and safe single retry to `pool.py` is self-contained (all three pool prompt sites share one `_send_agent_prompt` wrapper), adds 0 ms when `agy` transitions promptly to `working`, protects fixers from false `" ✓"` completion, and preserves reviewers' `collect_retries` budget for genuine incomplete-review retries.

## 4. Detailed Design

### 4.1. Sensor Extension (`herdr_review/sensor.py`)

In `state_from_payload(text: str)`:
- Read `cw = data.get("context_window")` and store `"context_window": _count(cw.get("context_window_size")) if isinstance(cw, dict) else 0`.
- This is an impersonal positive integer (`0` before account/model refresh or on the login screen; e.g. `1000000` once `agy` finishes startup initialization and repaints its banner/footer). No email, plan tier, or quota data is stored.
- Update `tests/unit/test_sensor.py` to expect `"context_window"` in the stored key set.

### 4.2. Shared Helpers in `herdr_review/agy.py`

Add constants and pure/injectable helpers to `herdr_review/agy.py`:

- Constants:
  - `READY_TIMEOUT_SEC = 30.0` — max wait for initial `<agent>.state.json` after `agent start`.
  - `READY_SUBSEQUENT_TIMEOUT_SEC = 10.0` — reduced max wait for subsequent `agy` reviewers in the same `start_reviewers_pool()` call after an earlier reviewer hit the 30 s missing-sensor timeout (observed max startup is 9.7 s; prevents 4×30 s from hitting a 2-minute shell timeout when `statusLine` breaks).
  - `READY_SETTLE_SEC = 10.0` — once `<agent>.state.json` exists, max extra time (capped by the overall `timeout_sec` deadline) to wait for `agent_state` to leave startup states (`"authenticating"`, `"initializing"`) and `context_window` to become `> 0`. Ensures login screens (`hre2cx`, where `context_window` stays `0`), trust dialogs, and future schema changes proceed promptly to `mcp_check()`.
  - `READY_POLL_SEC = 0.25` — default local filesystem polling interval while waiting for startup.
  - `READY_LIVENESS_SEC = 2.0` — interval between `herdr agent get` liveness checks while waiting.
  - `PROMPT_CONFIRM_SEC = 15.0` — max wait for a *new* post-prompt sensor transition after `herdr agent prompt` returns `rc=0` (0 ms on healthy starts that are already `working`).
  - `PROMPT_STALL_GRACE_SEC = 10.0` — additional sensor grace wait after `herdr agent prompt` returns `agent_prompt_stalled` (which already waited 5 s, giving ~15 s total from prompt submission). For `error_code == "timeout"` (already waited 30–60 s), grace is `0.0` (single immediate read).
  - `PROMPT_POLL_SEC = 0.25` — default local filesystem polling interval for prompt confirmation.
  - `STARTUP_STATES = frozenset({"authenticating", "initializing"})` — startup-only `agent_state` values that must NOT count as settled readiness or post-prompt work (kept separate from `busy_line()`, whose existing `_observe()` behavior stays intact).
- Helper `_is_settled_ready(state: dict) -> bool`:
  - `True` if `confirms(state)` is `True` (dialog already up — go straight to `mcp_check` / dialog refusal).
  - Otherwise `False` if `state.get("agent_state") in STARTUP_STATES`.
  - Otherwise `False` if `state.get("context_window") == 0` (exact integer `0` from `sensor.py`, indicating startup account/model refresh has not finished yet; legacy/minimal test fixtures omitting `"context_window"` do not stall here).
  - Otherwise `True`.
- `ReadyResult(status: Literal["ready", "timeout", "exited"], state: dict | None = None)`
- `wait_for_state(run_dir, agent, *, check_alive=None, timeout_sec=READY_TIMEOUT_SEC, settle_sec=READY_SETTLE_SEC, poll_sec=READY_POLL_SEC, liveness_sec=READY_LIVENESS_SEC, clock=time.monotonic, sleep=time.sleep) -> ReadyResult`:
  1. Compute `start = clock()`, `deadline = start + max(0.0, timeout_sec)`, `next_liveness = start + liveness_sec`, `settle_deadline: float | None = None`.
  2. Read `state = read_state(run_dir, agent)`.
     - If `state is not None`:
       - If `_is_settled_ready(state)`: return `ReadyResult("ready", state)` immediately (zero sleeps).
       - Otherwise set `settle_deadline = min(deadline, clock() + max(0.0, settle_sec))` on first sighting.
  3. Loop:
     - Compute `active_deadline = settle_deadline if settle_deadline is not None else deadline`.
     - If `clock() >= active_deadline`:
       - Return `ReadyResult("ready", state)` if `state is not None` (file exists and settle cap reached — proceed to `mcp_check`, never treating an existing state file as missing!), else `ReadyResult("timeout", None)`.
     - If `check_alive is not None and clock() >= next_liveness`:
       - If `not check_alive()` (`herdr agent get` returned `agent_not_found`; transient herdr errors return `True`):
         - Re-check `read_state(run_dir, agent)` once; if still `None`, return `ReadyResult("exited", None)`.
       - Update `next_liveness = clock() + liveness_sec`.
       - Re-check `read_state(run_dir, agent)` after `check_alive()` in case it appeared while `agent_get` ran (updating `state` / `settle_deadline` and returning `"ready"` if settled).
     - Recompute `active_deadline = settle_deadline if settle_deadline is not None else deadline` and `remaining = active_deadline - clock()`.
     - If `remaining <= 0`:
       - Return `ReadyResult("ready", state)` if `state is not None` else `ReadyResult("timeout", None)` (never calls `sleep()` with a negative value!).
     - Call `sleep(min(poll_sec, remaining))`.
     - Read `state = read_state(run_dir, agent)`; if `state is not None`:
       - If `_is_settled_ready(state)`: return `ReadyResult("ready", state)`.
       - If `settle_deadline is None`: set `settle_deadline = min(deadline, clock() + max(0.0, settle_sec))`.
- `prompt_status(state: dict | None, *, before_state: dict | None = None) -> Literal["missing", "confirm", "working", "error", "idle"]`:
  - Strict precedence matching `_observe()` while filtering stale pre-prompt snapshots and startup states:
    1. `state is None` → `"missing"`.
    2. Detect whether `state` is an unchanged snapshot of `before_state`:
       - `same_snapshot = before_state is not None and ((isinstance(state.get("seq"), int) and isinstance(before_state.get("seq"), int) and state["seq"] == before_state["seq"]) or (not (isinstance(state.get("seq"), int) and isinstance(before_state.get("seq"), int)) and state == before_state))`
       - If `same_snapshot`: return `"idle"` (no sensor event has fired since before `agent_prompt`; never falsely accept a stale pre-prompt `"working"`, `"error"`, or `tasks`/`subagents` snapshot!).
    3. `confirms(state)` → `"confirm"` (checked before work states because `agy` reports `agent_state: "tool_use"` alongside `confirm: true`).
    4. Active post-prompt work → `"working"` when ANY of:
       - `agent_state` is a non-empty string NOT in `("idle", "error", "authenticating", "initializing")` (e.g. `"working"`, `"tool_use"`, `"reviewing"`), OR
       - `pending_input` increased over `before_state` (`state.get("pending_input", 0) > (before_state or {}).get("pending_input", 0)`), OR
       - `tasks` or `subagents` increased over `before_state` (so pre-existing background tasks from a prior turn do not masquerade as prompt acceptance, while newly spawned tasks do).
    5. `state.get("agent_state") == "error"` → `"error"`.
    6. Otherwise (`"idle"`, `"authenticating"`, `"initializing"`, empty) → `"idle"`.
- `PromptCheck(outcome: Literal["working", "confirm", "error", "stalled", "fallback"], state: dict | None = None)`
- `confirm_prompt(run_dir, agent, *, herdr_ok: bool, before_state: dict | None = None, timeout_sec: float | None = None, poll_sec=PROMPT_POLL_SEC, clock=time.monotonic, sleep=time.sleep) -> PromptCheck`:
  - Default `timeout_sec`: `PROMPT_CONFIRM_SEC` (`15.0`) when `herdr_ok` is `True`, `PROMPT_STALL_GRACE_SEC` (`10.0`) when `herdr_ok` is `False` (callers pass `0.0` for `error_code == "timeout"`).
  - Compute `deadline = clock() + max(0.0, timeout_sec)`.
  - Loop:
    - Read `state = read_state(run_dir, agent)` and `st = prompt_status(state, before_state=before_state)`.
    - If `st in ("working", "confirm")`: return `PromptCheck(st, state)` immediately (0 ms on healthy starts!).
    - If `st == "error"`:
      - If `before_state is None` or `before_state.get("agent_state") != "error"`: this is a fresh post-prompt error → return `PromptCheck("error", state)` immediately.
      - If `before_state.get("agent_state") == "error"` (e.g., tab focus bumped `seq` while old `"error"` remained before the new turn started): keep polling until deadline; if still `"error"` at deadline, return `PromptCheck("stalled", state)` when `herdr_ok` else `PromptCheck("stalled", state)` (never immediately killing a retry on a carried-over prior-turn `"error"`).
    - Compute `remaining = deadline - clock()`.
    - If `remaining <= 0`:
      - If `st == "missing"` and `herdr_ok`: return `PromptCheck("fallback", None)`.
      - Return `PromptCheck("stalled", state)`.
    - Call `sleep(min(poll_sec, remaining))`.

### 4.3. Single-Tab Start Path (`herdr_review/session.py`, `launch.py`, `delegate.py`, `cli.py`)

In `start_single_tab_agent()`:
- Add optional keyword arguments `clock: Callable[[], float] = time.monotonic`, `sleep: Callable[[float], None] = time.sleep`, and `agy_poll_sec: float | None = None` (forwarded from `launch()`, `launch_delegate()`, and `cmd_launch()`/`cmd_delegate()`, where CLI honors `HERDR_REVIEW_POLL_SEC` via `poll_sec_from` when set, capped at `agy.READY_POLL_SEC` / `agy.PROMPT_POLL_SEC` so production defaults remain `0.25 s` while bats runs fast with `0.01 s`).
- **Pre-prompt readiness (after `herdr.agent_start` returns `r.ok`, before `mcp_check`):**
  - If `spec["kind"] == "agy"`:
    - Call `agy.wait_for_state(run_dir, spec["name"], check_alive=..., poll_sec=..., clock=clock, sleep=sleep)` where `check_alive` calls `herdr.agent_get(spec["name"])` and returns `False` only on `error_code == "agent_not_found"`.
    - `"exited"` → read `screen = herdr.mask(herdr.pane_read(pane_id) or "")` and raise `SessionError` (`failed to start: agent exited before its interface was ready`), aborting the run cleanly and leaving the tab open (also wrap `herdr.pane_read(pane_id)` in `herdr.mask(...)` in the adjacent `not r.ok` branch at `session.py:948`).
    - `"timeout"` → log `f"{spec['name']}: no agy state file within {int(agy.READY_TIMEOUT_SEC)}s; going by herdr's status alone"` and proceed to `mcp_check()` (soft fallback).
    - `"ready"` → proceed to `mcp_check()` (now reading the settled TUI, catching `agy-trust` and `agy-login`, and capturing a clean `before_screen`).
  - If `agent_start` returned `agent_not_ready`, keep existing `resolve_startup_dialog` path.
- **Prompt submission and post-prompt verification:**
  - Extract a private helper `_prompt_once_single_tab(...)` inside `session.py`:
    1. Capture `before_state = agy.read_state(run_dir, spec["name"]) if spec["kind"] == "agy" else None`.
    2. Call `r = herdr.agent_prompt(spec["name"], prompt_text, until="working", timeout_ms=timeout_ms)`.
    3. If `spec["kind"] == "agy"` and (`r.ok` or `r.error_code in ("agent_prompt_stalled", "timeout")`):
       - Gate on `before_state is not None or agy.read_state(run_dir, spec["name"]) is not None` (catches a state file that appeared during `agent_prompt` after a 30 s fallback, with 0 ms overhead when no file exists).
       - Call `check = agy.confirm_prompt(run_dir, spec["name"], herdr_ok=r.ok, before_state=before_state, timeout_sec=(0.0 if r.error_code == "timeout" else None), poll_sec=..., clock=clock, sleep=sleep)`.
       - `r.ok`:
         - `"working"` or `"fallback"` → keep `r` as `ok` (log on `"fallback"`).
         - `"confirm"` → log that prompt was accepted and agy waits for confirmation in tab; keep `r` as `ok` (prompt was delivered; do not retry or falsely abort a running session).
         - `"error"` → replace `r` with `HerdrResult(False, 1, error_code="agy_error", message="agy entered error state after prompt")`.
         - `"stalled"` → log false `working`; replace `r` with `HerdrResult(False, 1, error_code="agent_prompt_stalled", message="herdr reported working, but agy sensor stayed idle")`.
       - `not r.ok` (`agent_prompt_stalled` / `timeout`):
         - `"working"` → log that sensor reports new work; replace `r` with `HerdrResult(True, 0)` (no retry, no double prompt).
         - `"error"` → replace `r` with `HerdrResult(False, 1, error_code="agy_error", message="agy entered error state after prompt")` (no retry).
         - `"confirm"` or `"stalled"` → keep `r` as `agent_prompt_stalled` / `timeout`.
  - In the stall-retry branch (`not r.ok and r.error_code in ("agent_prompt_stalled", "timeout")`):
    - Run existing `_refuse_into_dialog(..., retry=True)`, `mcp_check`, Codex update check, and `screen_changed_materially(before_screen, again.screen)`.
    - For `spec["kind"] == "agy"`, re-read `agy.read_state(run_dir, spec["name"])` right before sending the second prompt: if `agy.prompt_status(state, before_state=before_state) == "working"`, log and treat as accepted (`r = HerdrResult(True, 0)`) without sending a duplicate prompt; if `"confirm"`, call `_refuse_into_dialog(..., retry=True)`.
    - Otherwise send the single retry through the same `_prompt_once_single_tab(...)` helper.
    - If `not r.ok` after the retry and `spec["kind"] == "agy"`, call `_refuse_into_dialog(spec, role_label, tab_id, run_dir, retry=True)` first (giving the exact confirmation-dialog message if the retry triggered a dialog), then raise the `agy`-safe `SessionError` (no `herdr agent prompt` command printed).

### 4.4. Pool Start, Prompt, Retry & Delegate Workflow (`herdr_review/pool.py`, `herdr_review/delegate.py`, `prompts/orchestrator.md`)

- **Pre-prompt readiness in `AgentPool._start_agent()`:**
  - Accept optional `agy_ready_timeout_sec: float = agy.READY_TIMEOUT_SEC` (so `start_reviewers_pool()` passes `agy.READY_SUBSEQUENT_TIMEOUT_SEC` (`10.0`) to subsequent `agy` reviewers once an earlier reviewer in the same call timed out waiting for the sensor).
  - Use `agy_poll_sec = min(self.poll_sec, agy.READY_POLL_SEC) if self.poll_sec > 0 else agy.READY_POLL_SEC` so `HERDR_REVIEW_POLL_SEC=0.01` speeds up bats without changing `5.0 s` production `wait` loops.
  - When `r.ok` and `spec["kind"] == "agy"` (before `mcp_check`):
    - Call `agy.wait_for_state(self.run_dir, name, check_alive=..., timeout_sec=agy_ready_timeout_sec, poll_sec=agy_poll_sec, clock=self.clock, sleep=self.sleep)`.
    - After waiting, call `self._reload()` and check `if self.status.agent(name)["state"] in TERMINAL_STATES: return False` (so a concurrent `run fail` arriving during the wait is never overwritten with `"idle"`).
    - `"exited"` → `return self._set_state(name, "failed", reason="agent exited before its interface was ready", last_screen=self._pane_screen(pane), generation=generation)`.
    - `"timeout"` → log `f"{name}: no agy state file within {int(agy_ready_timeout_sec)}s; going by herdr's status alone"`, set `a["agy_state_missing"] = True`, mark/save, and continue to `mcp_check()`.
    - `"ready"` → continue to `mcp_check()`.
  - Because `Runner.start_fixer()` calls `_start_agent()`, fixers get the readiness wait automatically before the orchestrator calls `run prompt`.
- **Single concrete contract for `_send_agent_prompt()` and `_apply_prompt_result()` in `AgentPool`:**
  - Add `_send_agent_prompt(self, name: str, text: str, *, timeout_ms: int = PROMPT_TIMEOUT_MS, allow_agy_retry: bool = True) -> HerdrResult` called from all three pool prompt sites:
    1. `_send_review_prompt`
    2. `_prompt_current` (`run prompt`)
    3. `collect_reviewers` retry
  - For non-`agy` agents: calls `self.herdr.agent_prompt(name, text, until="working", timeout_ms=timeout_ms)` directly.
  - For `agy` agents:
    1. Capture `before_state = self._agy_state(name)`.
    2. Capture `before_screen = self.herdr.agent_read(name, source="visible", lines=SCREEN_LINES)` when `allow_agy_retry` and `before_state is not None` (needed for safe retry check if stalled).
    3. Call `r = self.herdr.agent_prompt(name, text, until="working", timeout_ms=timeout_ms)`.
    4. If (`r.ok` or `r.error_code in ("agent_prompt_stalled", "timeout")`) and (`before_state is not None or self._agy_state(name) is not None`):
       - Call `check = agy.confirm_prompt(self.run_dir, name, herdr_ok=r.ok, before_state=before_state, timeout_sec=(0.0 if r.error_code == "timeout" else None), poll_sec=agy_poll_sec, clock=self.clock, sleep=self.sleep)`.
       - Map `check.outcome` to a single concrete `HerdrResult`:
         - `"working"` → `HerdrResult(True, 0)` (log if upgraded from stall).
         - `"fallback"` → log and keep `r` (`HerdrResult(True, 0)`).
         - `"confirm"` → `HerdrResult(False, 1, error_code="agy_confirm", message=AGY_CONFIRM_REASON)`.
         - `"error"` → `HerdrResult(False, 1, error_code="agy_error", message="agy entered error state after prompt")`.
         - `"stalled"` → `HerdrResult(False, 1, error_code="agent_prompt_stalled", message=("herdr reported working, but agy sensor stayed idle" if r.ok else r.message))`.
    5. **One safe in-place retry** when `allow_agy_retry` is `True` and `r.error_code == "agent_prompt_stalled"` and `before_state is not None` and `agy.prompt_status(before_state) == "idle"`:
       - Re-check sensor: if `agy.prompt_status(self._agy_state(name), before_state=before_state)` is `"working"` → return `HerdrResult(True, 0)`; if `"confirm"` → return `"agy_confirm"`; if `"error"` → return `"agy_error"`.
       - Call `again = mcp_check(self.herdr, name, kind="agy")`: if `again.resolved` and not `again.refusal` and `(before_screen is None or again.screen is None or not screen_changed_materially(before_screen, again.screen))`:
         - Log `f"{name}: agy prompt stalled while sensor stayed idle; retrying once"`.
         - Send one retry via `_send_agent_prompt(name, text, timeout_ms=timeout_ms, allow_agy_retry=False)` and return its result.
  - Update `_apply_prompt_result()`:
    - On `r.ok`: set `a["prompted"] = True`, clear stale `a["reason"] = None` (and `a["last_screen"] = None` when reviving from `TERMINAL_STATES`), and transition to `"working"`.
    - Explicit `elif code == "agy_confirm":` (before `else:`): set `a["prompted"] = True`, `_set_state(name, "blocked", reason=AGY_CONFIRM_REASON, generation=generation)`.
    - Explicit `elif code == "agy_error":` (before `else:`): set `a["prompted"] = True`, `_set_state(name, "failed", reason=r.message, last_screen=self._last_screen(name), generation=generation)` + `_stop_queue_holder(agent=name)`.
    - In `collect_reviewers()` (`pool.py:1421-1424`): after `self._send_review_prompt(n)`, check `if self.status.agent(n)["state"] in TERMINAL_STATES:` and record in `failed[n]` (matching lines 1441–1444) instead of unconditionally appending to `pending`.
- **Delegate tab label & `aborted` revival (`herdr_review/delegate.py`):**
  - Update `DelegateWorkflow._label()` (`delegate.py:442-446`) so `role == "delegate"` returns `self._base_label(name)` for `state in ("starting", "working", "prompt_stalled")` (no `" ⏳"`, matching `README.md:314`), `" ✓"` for `done`, and `super()._label()` for `failed`/`gone`/`blocked`.
  - Override `DelegateWorkflow.prompt()`: after `super().prompt(...)`, if the delegate worker transitioned to `"working"` while `phase == "aborted"`, transition `status` from `("aborted",)` to `"delegated"` with `abort_reason=None` so `status`, `/herdr-review:done`, and `close` stay consistent with the live tab.
- **Orchestrator fixer prompt (`prompts/orchestrator.md`):**
  - In Phases 4 & 5, note that if `run prompt {FIXER_NAME} --file ...` returns `state: "prompt_stalled"`, read the fixer's screen (`herdr agent read`) before waiting or retrying instead of proceeding straight to `run wait`.

### 4.5. Documentation

- **`README.md`:**
  - In **Antigravity CLI**, document that `herdr-review` waits up to 30 s after `agent start` for the sensor's state file and completed startup initialization (`context_window` reported and startup states cleared, capped at 10 s once the file appears) before checking dialogs and sending the initial prompt (soft fallback with a `runner.log` warning if the file never appears), confirms prompt acceptance against new sensor transitions (catching false `working`, avoiding duplicate prompts when `agy` is already busy, and performing one safe retry if the sensor stays idle).
  - In **Troubleshooting**, document recovery strictly by role:
    - **Delegate (`phase: delegated`):** read the tab first (`herdr agent read`) and run `<runner> run prompt <agent> --run <run_dir>` only if the transcript is empty / handoff never started (never when it finished without `run finish` or asked a question; dialog safety requires a readable sensor file). For an `aborted` launch, close and relaunch (or inspect the tab and type by hand only if idle with no dialog).
    - **Orchestrator:** `run prompt` does not apply (orchestrators are not in `agents`); inspect the tab and type the prompt by hand only if idle with no dialog, or close and relaunch.
    - **Reviewers / Fixer:** `<runner> run prompt <agent> --run <run_dir>` (with `--file <task.md>` for the fixer).
- **`skills/delegate/SKILL.md`:**
  - Update Section 6 timing note (`"typically takes 15–60 s"` → note it can take longer if an `agy` agent is slow to start or retries once).
  - In Section 7 (**Later**), document `<runner> run prompt "<name>" --run "<run_dir>"` with the precondition to read the tab first and use it only when the delegate sits idle on an empty transcript (noting that for `agy` it refuses to send while a readable sensor file reports a confirmation dialog, unlike raw `herdr agent prompt`).

### 4.6. Testing Strategy

- **Unit tests (`tests/unit/`):**
  - `test_sensor.py`: verify `"context_window"` extracted from `context_window.context_window_size` (0 when absent/invalid, positive integer when present; no PII/quota stored).
  - `test_agy.py`: direct tests for `wait_for_state` (already settled, delayed file appearance, `initializing`/`authenticating` and `context_window: 0` waiting until settled, 10 s settle cap proceeding to `"ready"` on login/missing `context_window`, early exit via `check_alive` without negative sleep when `check_alive` crosses deadline, transient liveness error ignored, 30 s timeout) and `prompt_status` / `confirm_prompt` (`working`, `confirm` taking precedence over `tool_use`, stale pre-prompt `"error"` / `"working"` / `tasks` ignored when `seq` unchanged, fresh `"error"` failing cleanly, `authenticating`/`initializing` treated as non-working, `stalled`, `fallback`, `agent_prompt_stalled` upgraded to `working` after delayed transition at t=6 s).
  - `test_session.py`, `test_launch.py`, `test_delegate.py`: delayed sensor readiness before `mcp_check` (login/trust screen caught after startup wait; `before_screen` is settled TUI), timeout soft fallback, early exit abort with masked `pane_read`, false `working` triggering safe retry and aborting if retry also stays `idle` (plus `_refuse_into_dialog` after retry), delayed `dlw8h1` transition at t=6 s suppressing double prompt, `agy_error` abort without retry, `confirm` after `r.ok` accepted without retry, state file appearing *during* `agent_prompt` after 30 s fallback still checked, `DelegateWorkflow._label()` omitting `" ⏳"` and `DelegateWorkflow.prompt()` reviving `aborted` → `delegated`.
  - `test_runner_start.py`, `test_runner_wait.py`, `test_runner_collect.py`, `test_pool.py`, `test_design_review.py`: reviewer and fixer readiness wait, sequential 10 s cap after first missing-sensor timeout, concurrent `run fail` during wait preserved via `_reload()`, early exit failure, timeout fallback logging once (`agy_state_missing`), false `working` triggering one safe in-place retry in `_send_agent_prompt` and falling back to `prompt_stalled` on second miss, stale `reason`/`last_screen` cleared on recovery to `working`, `collect_reviewers()` recording immediate `failed` on `agy_error`, `confirm` becoming `blocked` with `prompted=True`, `run prompt` on fixer/delegate verifying via sensor.
  - Existing tests (`RunnerBase.runner()`, `AgyWaitTest`, `test_runner_collect.py`, `test_session.py`, `test_launch.py`, `test_delegate.py`): provide coherent `(clock, sleep)` pairs and default sensor states in setup (and explicitly unlink the state file in `AgyWaitTest.test_without_a_state_file_herdr_judges_and_the_log_says_so_once`) so the entire unit suite runs fast with zero real sleeping.
- **Bats tests (`tests/fake-herdr/herdr`, `tests/bats/run.bats`, `tests/bats/delegate.bats`):**
  - Update `tests/fake-herdr/herdr` so `agent start` records started agents (default `agent get` returns `idle`), extracts `--settings <path>` on `agent start --kind agy` to derive `<agent>.state.json`, and writes `"idle"` (`"seq": 0`, `"context_window": 1000000`) on `agent start` and `"working"` (`"seq": 0`, `"context_window": 1000000`) on successful `agent prompt` by default unless overridden in `FAKE_HERDR_SCENARIO` (for delayed startup, missing state file, or false-`working` `"idle"`).
  - Verify existing `tests/bats/run.bats` `agy` test passes fast (real `herdr-review sensor` overwrites `"seq": 0`) and add end-to-end bats coverage for `agy` startup wait and false-`working` recovery.
- **Live verification (`tests/SMOKE.md` item 15, only with user approval):** confirm on one real `agy` start that `context_window` transitions from `0` to `> 0` as account/model refresh completes.
- **Privacy & cleanliness:** Use placeholder emails and paths in all tests and docs. Stage files strictly by explicit path (`docs/session-transfer-*.md` and `.mcp.json` remain untracked). Remove `docs/superpowers/` before any PR.

## 5. Open Decisions Left to Implementation / Builder

- Exact wording of `runner.log` lines (consistent with existing style in `pool.py` and `session.py`).
- Exact helper decomposition inside `tests/unit/` for fake clocks and simulated `agy` sensor transitions.
