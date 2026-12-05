# Design: `agy` login screen refusal, unquoted runner prefix rules, and `collected` build-queue guard

**Date:** 2026-12-05  
**Branch:** `fix/agy-login-permissions-and-collected-queue`

## Intent

Fix three production failure modes observed during live multi-agent reviews on `herdr-review` v0.9.0:

1. **`agy` not-signed-in login screens (`hre2cx`):** `herdr agent start` reports `interactive_ready: true` (`agent_status: "idle"`) when Antigravity CLI (`agy`) opens its login screen. Because `dialogs.py` does not recognise it, `session.py` types the initial prompt into the login menu (selecting Google OAuth) and, after the prompt stalls, retries once more and types the prompt into the OAuth `authorization code...` field.
2. **`agy` orchestrator / delegate permission prompts (`hrgmwz`):** Empirically verified on `agy 1.5.25` that quoting the executable path (`"/path/to/herdr-review" run ...`) disables `agy`'s prefix rule matching completely (`command("<runner>" ...)` and `command(<runner> ...)` both fail to match a quoted binary). As a result, `agy` in `--mode auto` stops and asks the user for confirmation on the orchestrator's own `herdr-review run ...` and `herdr-review status ...` calls.
3. **`collected` reviewer hijacking the build queue (`hrzaew`):** A reviewer that already finished and was marked `collected` left a background monitor running and later acquired `herdr-review exclusive` three times (holding `exclusive.lock` for >15 minutes), starving active reviewers across concurrent runs. `exclusive._taken_off()` currently rejects only `failed` and `gone`, leaving `collected` allowed, and `collect_reviewers()` does not stop a queue holder when transitioning an agent to `collected`.

## Goals, Non-goals, and Anti-goals

### Goals
- Detect and refuse both `agy` login screens before any prompt is sent, across single-tab launches (`launch`, `delegate`) and pool starts (`start-reviewers`, `start-fixer`), leaving the tab open for inspection.
- Scope startup dialog recognition by agent `kind` when `kind` is passed, while preserving `kind=None` backwards compatibility.
- Prevent `start_single_tab_agent()` from sending a blind second prompt after a stall when the visible screen changed materially (defense-in-depth against unknown menus/wizards), while still allowing legitimate retries when only minor status/mode lines updated.
- Stop quoting `{RUNNER}` / `<runner>` in prompts and skills whenever the path is shell-safe (`shlex.quote(s) == s`), emit only working unquoted `agy` prefix allow-rules, and preserve safe quoting for paths containing spaces or shell metacharacters.
- Refuse `herdr-review exclusive` for agents in state `collected`, and stop any queue holder of an agent when `collect_reviewers()` marks it `collected`.

### Non-goals
- Do **not** add `git -C` / `-c core.quotePath=false` permission allow-rules for worktree inspection commands in `agy.py` (explicitly deferred).
- Do **not** auto-answer or automate OAuth login in `agy`.
- Do **not** change `run.json`'s `"runner"` field (stays raw path) or `collect`'s JSON response schema.

### Anti-goals
- **Never** use `command(regex:"<runner>" run(?: .*)?)` in `agy` settings: empirical testing on `agy 1.5.25` proved `regex:` with `.*` matches chained commands (`&& ...`), creating a command-chaining bypass.
- **Never** emit unquoted `command(<runner> ...)` rules when `<runner>` contains spaces or shell metacharacters (which `agy` splits on whitespace into broken tokens).
- **Never** rely on strict byte-for-byte screen equality for the stalled-prompt retry guard: `agy` asynchronously paints `> Auto mode: ...` and `• auto` on the bottom lines ~1 s after startup on healthy runs.

---

## Part 1 — `agy` login screen refusal, `kind` scoping, and retry screen-change guard

### 1.1 `herdr_review/dialogs.py`

Add `agy-login` recognition and refusal matching both confirmed verbatim `agy 1.5.25` screens (resilient to narrow-pane line wraps via `_flat()`):

- **Screen #1 (login-method selector):**
  `Welcome to the Antigravity CLI. You are currently not signed in.` / `Select login method:` + `Google OAuth`
- **Screen #2 (OAuth code prompt):**
  `After authenticating, copy the code displayed in the browser and paste it below:` / `Open the URL below in your browser:` + `authorization code...`

Pattern and refusal constants:
```python
AGY_LOGIN = re.compile(
    r"welcome to the antigravity cli\.\s*you are currently not signed in"
    r"|select login method:.*google oauth"
    r"|after authenticating,\s*copy the code displayed in the browser"
    r"|open the url below in your browser:.*authorization code\.\.\.",
    re.IGNORECASE,
)
AGY_LOGIN_REFUSAL = (
    "agy is not signed in and shows its login screen; herdr-review never answers login prompts. "
    "Sign in once by hand (run `agy` in a terminal) and retry."
)
```

Update `REFUSALS` and `MCP_UNCHECKED`:
- Add `"agy-login": AGY_LOGIN_REFUSAL` to `REFUSALS`.
- Update `MCP_UNCHECKED` wording from `agy's trust` to `agy's trust or login screen`.

Extend `DialogOutcome` with a non-comparing `screen` field so callers reuse the already-read screen without extra `herdr agent read` calls or breaking existing `DialogOutcome(...) == ...` tests:
```python
@dataclass(frozen=True)
class DialogOutcome:
    resolved: bool
    refusal: str | None = None
    codex_update: bool = False
    codex_updating: bool = False
    codex_ready: bool = False
    screen: str | None = field(default=None, compare=False, repr=False)
```
Populate `screen=screen` on returns from `mcp_check()` (when a screen was read) and `resolve_startup_dialog()`.

Add optional keyword-only `kind: str | None = None` to:
- `recognize(screen: str, *, kind: str | None = None)`
- `mcp_check(herdr, name: str, *, kind: str | None = None)`
- `_settle(herdr, name: str, *, kind: str | None = None)`
- `resolve_startup_dialog(herdr, name: str, *, kind: str | None = None)`

Kind matching rules inside `recognize()`:
- `claude-mcp`, `claude-add-dir` → checked when `kind in (None, "claude")`
- `agy-trust`, `agy-login` → checked when `kind in (None, "agy")`
- `claude-trust` → checked when `kind in (None, "claude")` (stays after `agy-trust` for `kind=None`)
- `codex-trust` → checked when `kind in (None, "codex")`
- `grok-trust` → checked when `kind in (None, "grok")`

Add `screen_changed_materially(before: str, after: str) -> bool` in `dialogs.py`:
- Extract normalized non-empty lines from each screen: strip ANSI escapes (`ANSI_ESCAPE`), strip box-drawing characters (`BOX_DRAWING`), collapse whitespace (`WHITESPACE`), strip ends, drop empty lines.
- Let `before_set = set(before_lines)` and `after_set = set(after_lines)`.
- If `not before_set`: return `False` (a blank screen at initial paint finishing its normal render is allowed to retry; any known refusal or Codex update screen is already checked before this guard).
- Return `True` when either:
  1. `len(before_set & after_set) < len(before_set) / 2` (screen replaced — wizard/menu navigation, cleared/crashed screen), OR
  2. `len(after_set - before_set) >= 3` (substantial new content — unknown modal dialog, multi-line error, agent reply, or wrapped prompt already sitting in composer).
- Otherwise return `False` (identical screen, or 1–2 volatile status/mode lines updated such as `agy`'s async `> Auto mode: ...` + `• auto`).

### 1.2 `herdr_review/session.py` & `herdr_review/pool.py`

- Pass `kind=spec["kind"]` to `mcp_check()` and `resolve_startup_dialog()` in both `session.py:start_single_tab_agent()` and `pool.py:AgentPool._start_agent()`.
- In `session.py:start_single_tab_agent()`:
  - Capture `before_screen = outcome.screen if outcome is not None else None` after startup checks succeed.
  - When prompt #1 fails with `agent_prompt_stalled` or `timeout`, run existing checks (`_refuse_into_dialog`, `again = mcp_check(..., kind=spec["kind"])`, `again.refusal`, `not again.resolved`, Codex startup update check).
  - Then, before sending the second prompt, check:
    ```python
    if before_screen is not None and again.screen is not None and screen_changed_materially(before_screen, again.screen):
        raise SessionError(
            f"{role_label} '{profile}': the first prompt stalled and the screen changed unexpectedly "
            f"(an unknown dialog or menu may be open); no second prompt was sent.\n"
            f"Tab {tab_id} is left open for inspection.\n"
            f"Run directory: {run_dir}"
        )
    ```
  - Existing `SessionError` handler transitions phase to `aborted` with `abort_reason` and leaves `tab_id` open.

---

## Part 2 — Unquoted runner invocation & working `agy` allow-rules

### 2.1 Shell-safe runner formatting

Python's `shlex.quote(str(runner))` already leaves paths composed solely of `[A-Za-z0-9_@%+=:,./-]` completely unquoted (e.g. `/home/zinin/.gemini/config/plugins/herdr-review/bin/herdr-review`) and single-quotes paths containing spaces or shell metacharacters (e.g. `'/opt/my hr/bin/herdr-review'`).

- Add a thin shared helper `runner_cmd(runner: Path | str) -> str` (in `herdr_review/render.py`, returning `shlex.quote(str(runner))`) and `is_unquoted_safe(value: Path | str) -> bool` (or inline `bool(s) and shlex.quote(s) == s` in `agy.py` so `agy.py` stays stdlib-only).
- Keep the existing `{RUNNER}` placeholder name across all 11 prompt templates so placeholder contracts remain unchanged.
- In `scope.py` (`exclusive_rules`, `supervision_rules`, `kind_rules`, `fixer_skeleton`), `launch.py`, `delegate.py`, and `design_review.py`: pass `"RUNNER": runner_cmd(runner_path)` when rendering templates (keep `"runner": str(runner_path)` raw in `run.json`).

### 2.2 Prompt templates (`prompts/*.md`)

Remove surrounding double quotes from `"{RUNNER}"` (and escaped `\"{RUNNER}\"` in `supervise-reviewers.md:26`) across all 11 templates:
- `prompts/orchestrator.md`
- `prompts/supervise-reviewers.md`
- `prompts/agy-orchestrator.md`
- `prompts/agy-delegate.md`
- `prompts/agy.md`
- `prompts/codex-delegate.md`
- `prompts/delegate.md`
- `prompts/design-caller.md`
- `prompts/exclusive.md`
- `prompts/fixer-commit-auto.md`
- `prompts/fixer-commit-decision.md`

Verify safe handling of spaces:
- `prompts/supervise-reviewers.md:26`: `herdr agent prompt <name> "... through {RUNNER} exclusive -- <command>, as your prompt says."` — for spaceless paths renders unquoted; for paths with spaces renders `'/opt/my hr/bin/herdr-review'`, where single quotes are literal inside double quotes.
- `prompts/fixer-commit-auto.md` & `prompts/fixer-commit-decision.md`: `{RUNNER} exclusive -- git commit --only -F "{RUN_DIR}/..."` — `shlex.split()` keeps paths with spaces whole via `shlex.quote`.

Explicitly instruct `agy` agents not to add quotes around `{RUNNER}`:
- `prompts/agy-orchestrator.md`: `"Run them as written: do not add quotes around {RUNNER}, no redirection (\`2>&1\`, \`>\`, \`<\`), no \`$(…)\`, backticks or \`<(…)\` — they turn off agy's prefix rules, and auto mode would then ask with nobody to answer."`
- `prompts/agy-delegate.md`: same note for `{RUNNER}` commands.
- `prompts/design-caller.md` (line 25, Antigravity CLI bullet): same note for `{RUNNER}` commands.

### 2.3 `herdr_review/agy.py`

Update `orchestrator_rules(runner)` and `delegate_rules(runner)`:
- Drop all dead `command("<runner>" ...)` rules.
- Let `r = str(runner)` and `safe = bool(r) and shlex.quote(r) == r`.
- `orchestrator_rules(runner)`:
  - Always include `["command(herdr agent read)", "command(herdr agent send-keys)", "command(herdr agent prompt)"]`.
  - Append `[f"command({r} run)", f"command({r} status)"]` only when `safe` is `True`.
- `delegate_rules(runner)`:
  - Return `[f"command({r} run {sub})" for sub in ("finish", "fail", "notify", "phase")]` when `safe` is `True`, else `[]`.

### 2.4 Skills (`skills/*/SKILL.md`) & `README.md`

- In `skills/review/SKILL.md`, `skills/design-review/SKILL.md`, `skills/delegate/SKILL.md`, and `skills/auto-decide/SKILL.md`:
  - Replace `"<runner>"` with `<runner>` in all command examples and bash blocks.
  - Clarify in the runner-resolution / `BypassSandbox` paragraph: substitute `<runner>` without quotes (quote it only if the path contains spaces), because quoting the executable disables `agy` prefix permission matching.
  - Keep every skill body under `AGY_SKILL_MAX_BYTES`.
  - In `skills/design-review/SKILL.md`: mention `agy`'s trust/login screens next to never-answered dialogs.
- In `README.md`:
  - Antigravity CLI & Troubleshooting sections: note that `herdr-review` refuses `agy`'s login screen without typing into it (sign in once by hand with `agy`), and that runner commands are emitted unquoted for spaceless paths so `agy` prefix allow-rules match.

---

## Part 3 — Block `collected` reviewers from `exclusive` & stop holder on `collect`

### 3.1 `herdr_review/exclusive.py`

In `_taken_off(where, agent)`:
- Reject `state == "collected"` in addition to `"failed"` and `"gone"`:
  ```python
  if state == "collected":
      return "already has its review collected", "review already collected"
  ```
- Update `_taken_off()` docstring accordingly.
- Because `exclusive.run()` checks `_taken_off()` both before waiting for the lock (line 665) and again after acquiring the lock and writing `exclusive.json` (line 699), a wrapper that was already waiting when the reviewer was collected will also refuse to run once its turn arrives.

### 3.2 `herdr_review/pool.py`

In `AgentPool.collect_reviewers()`:
- Immediately after `if self._set_state(n, "collected", generation=generation):` succeeds — in both the `failed`/`gone`-with-valid-file branch (line 1324) and the `idle`/`done`/`unknown`-with-valid-file branch (line 1338) — call:
  ```python
  self._stop_queue_holder(agent=n)
  ```
- This mirrors `fail()` (line 1208) and `_agent_exited()` (line 640), ensuring all three `TERMINAL_STATES` (`collected`, `failed`, `gone`) symmetrically stop any queue holder started in the narrow race window between `_observe()` and `_set_state()`.

### 3.3 `README.md`

Update the **Builds and tests** bullet to note that `collect` also stops any queue holder left by a collected reviewer and the wrapper refuses further commands once a reviewer is `collected`.

---

## Testing & Verification Plan

All changes follow TDD (failing test first, then minimal implementation, then full `tests/run.sh`):

1. **`tests/unit/test_dialogs.py`:**
   - Verbatim `agy` login Screen #1 and Screen #2 fixtures (wide + narrow-pane wrapped + clipped top) → `recognize()` returns `("agy-login", None)`; `mcp_check()` and `resolve_startup_dialog()` return `DialogOutcome(resolved=False, refusal=AGY_LOGIN_REFUSAL)` without sending any keys.
   - `kind` scoping tests: `agy-login` / `agy-trust` match `kind="agy"` and `kind=None`, not `kind="claude"`/`"codex"`; `claude-mcp` / `claude-add-dir` / `claude-trust` match `kind="claude"` and `kind=None`, not `kind="agy"`/`"codex"`; `codex-trust` and `grok-trust` scoped to their kinds; `kind="opencode"`/`"gemini"` match none.
   - `DialogOutcome.screen` populated without breaking equality with `DialogOutcome(resolved=...)`.
   - `screen_changed_materially()` unit tests: identical screen (`False`), `agy` async `Auto mode` + `• auto` 2-line update (`False`), blank-to-banner (`False`), login Screen #1 → Screen #2 (`True`), banner + 3-line unknown modal (`True`), non-empty → empty (`True`).
2. **`tests/unit/test_session.py`, `tests/unit/test_launch.py`, `tests/unit/test_runner_start.py`:**
   - `start_single_tab_agent()` refuses `agy` login Screen #1 and Screen #2 before prompting (0 `agent_prompt` calls, 0 `agent_send_keys` calls, phase `aborted`, tab left open).
   - `start_single_tab_agent()` aborts without a 2nd prompt when prompt #1 stalls and the screen transitions to `agy-login` Screen #2 OR changes materially to an unknown wizard/modal screen; still retries once when only 1–2 status/mode lines updated.
   - `pool.py`: `agy` reviewer or fixer on login screen fails cleanly without keys/prompt.
   - Fix legacy cross-kind fixtures in `tests/unit/test_runner_start.py` (lines 179 and 480) to use `claude-opus` when testing Claude dialogs.
3. **`tests/unit/test_agy.py`, `tests/unit/test_prompts.py`, `tests/unit/test_plugin.py`:**
   - `agy.py`: spaceless runner emits unquoted `command(<runner> run)` / `command(<runner> status)` (and delegate equivalents) with zero quoted rules; runner path with spaces omits broken runner rules while preserving `herdr agent ...` rules (orchestrator) and returning `[]` (delegate).
   - `test_prompts.py`: spaceless runner renders unquoted across orchestrator, design-caller, delegate, supervision, exclusive, fixer skeletons, and kind rules; runner with spaces renders safely single-quoted (`shlex.split` test passes; `herdr agent prompt "..."` remains valid bash).
   - `test_plugin.py`: assert no bash block in any skill quotes `"<runner>"`, and all skills stay under `AGY_SKILL_MAX_BYTES`.
4. **`tests/unit/test_exclusive.py`, `tests/unit/test_runner_queue.py`, `tests/unit/test_runner_collect.py`:**
   - Update `test_exclusive.py` (line 484): move `"collected"` out of allowed states into refused states (`already has its review collected`; `runner.log` records `refused: review already collected`), both before waiting and when collected while waiting for the lock.
   - Test `collect_reviewers()` calls `_stop_queue_holder(agent=n)` when marking a reviewer `collected` (stopping a running wrapper in the race window).
5. **Full verification:** Run `tests/run.sh` (unit + bats) and verify all tests pass with zero warnings/regressions. Clean up temporary `/tmp/agy-perm-test*.log` files created during investigation.
