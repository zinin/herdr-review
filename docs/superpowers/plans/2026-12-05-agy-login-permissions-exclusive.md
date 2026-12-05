# `agy` Login Refusal, Unquoted Runner Prefix Rules, and `collected` Queue Guard — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Refuse `agy` login screens (and materially-changed screens before stalled-prompt retry), restore working `agy` prefix allow-rules by dropping unnecessary quotes around the runner binary, and block `collected` reviewers from acquiring or holding `herdr-review exclusive`.

**Architecture:** Three focused changes along existing module boundaries: (1) extend `dialogs.py` with `agy-login`, optional `kind` scoping, non-comparing `DialogOutcome.screen`, and `screen_changed_materially()`, wired into `session.py` and `pool.py`; (2) introduce `runner_cmd()` (`shlex.quote`) in `render.py`, emit only unquoted safe `agy` prefix rules in `agy.py`, and remove hardcoded quotes around `{RUNNER}` / `<runner>` across prompts and skills; (3) refuse `state == "collected"` in `exclusive._taken_off()` and call `_stop_queue_holder(agent=n)` in `pool.AgentPool.collect_reviewers()`.

**Tech Stack:** Python 3 stdlib (`re`, `shlex`, `dataclasses`, `unittest`), Markdown prompt templates and Agent Skills, Bash (`tests/run.sh`, `bats`).

**Spec:** `docs/superpowers/specs/2026-12-05-agy-login-permissions-exclusive-design.md`

## Global Constraints

- Never use `command(regex:...)` rules in `agy.py`; only plain prefix `command(<words>)` rules.
- Never emit unquoted `command(<runner> ...)` rules when `runner` is empty or `shlex.quote(str(runner)) != str(runner)`.
- Do not add `git -C` / `-c core.quotePath=false` permission rules to `agy.py` (out of scope).
- Keep `run.json["runner"]` as the raw path (never shell-quoted) and preserve `collect`'s JSON schema.
- Keep all 11 prompt templates' placeholder sets unchanged (`EXPECTED` in `tests/unit/test_prompts.py` stays identical).
- Keep every skill body under `AGY_SKILL_MAX_BYTES` and keep `without $(...)` phrasing intact in `skills/*/SKILL.md` (`tests/unit/test_plugin.py`).
- Inside Antigravity's sandbox, `.git` is read-only; run `git add` / `git commit` with `BypassSandbox: true` when sandboxed git fails.

## Review Focus

- Narrow-pane line wraps, ANSI escapes, and clipped top lines on both `agy` login screens must still match `agy-login` without sending keys (pinned in Task 1).
- Healthy `agy` startup painting `> Auto mode: ...` and `• auto` on 2 bottom lines (and blank-to-banner initial render) must not false-positive `screen_changed_materially()`, while an unknown wizard/modal or screen clear must block the stalled-prompt retry (pinned in Tasks 1 and 2).
- Cross-kind startup screens (e.g., Claude text on a Codex agent or `agy` login text on a Claude agent) must not match foreign CLI dialogs once `kind` is passed, while `kind=None` stays backwards compatible (pinned in Tasks 1 and 2).
- Runner paths containing spaces or shell metacharacters (`)` / `$`) must remain shell-valid in rendered prompts (including inside `herdr agent prompt "..."` and `shlex.split` commit commands) and must omit broken runner prefix rules in `agy.py` while keeping `herdr agent ...` rules (pinned in Task 3).
- Race between `collect_reviewers()` and `exclusive.run()` — a wrapper waiting when the reviewer is collected must refuse once its turn arrives, and a wrapper holding the queue when `collect_reviewers()` transitions either a `done`/`idle` or `failed`/`gone` reviewer to `collected` must be stopped (pinned in Task 5).

---

## File Structure

- `herdr_review/dialogs.py` — `agy-login` refusal, `kind` scoping, `DialogOutcome.screen`, `screen_changed_materially()`
- `herdr_review/session.py` — pass `kind=spec["kind"]` and guard stalled-prompt retry with `screen_changed_materially()`
- `herdr_review/pool.py` — pass `kind=spec["kind"]` in `_start_agent()`; call `_stop_queue_holder(agent=n)` in `collect_reviewers()`
- `herdr_review/render.py` — add `runner_cmd(runner: Path | str) -> str`
- `herdr_review/agy.py` — emit only safe unquoted `command(<r> ...)` rules in `orchestrator_rules()` and `delegate_rules()`
- `herdr_review/scope.py`, `herdr_review/launch.py`, `herdr_review/delegate.py`, `herdr_review/design_review.py` — pass `runner_cmd(runner_path)` into template `"RUNNER"`
- `prompts/{orchestrator,supervise-reviewers,agy-orchestrator,agy-delegate,agy,codex-delegate,delegate,design-caller,exclusive,fixer-commit-auto,fixer-commit-decision}.md` — remove quotes around `{RUNNER}`; add "do not add quotes around `{RUNNER}`" to `agy` rules
- `skills/{review,design-review,delegate,auto-decide}/SKILL.md` — remove quotes around `<runner>`; document unquoted prefix rule requirement and `agy` login screen refusal
- `herdr_review/exclusive.py` — refuse `state == "collected"` in `_taken_off()`
- `README.md` — document `agy` login refusal, unquoted runner prefix matching, and `collected` queue handling
- Tests: `tests/unit/{test_dialogs,test_session,test_launch,test_runner_start,test_agy,test_prompts,test_plugin,test_exclusive,test_runner_queue}.py`

---

### Task 1: `agy` login refusal, `kind` scoping, `DialogOutcome.screen`, and `screen_changed_materially()`

**Files:**
- Modify: `herdr_review/dialogs.py:35-92,151-243`
- Test: `tests/unit/test_dialogs.py`

**Interfaces:**
- Consumes: none (standalone module).
- Produces:
  - `AGY_LOGIN: re.Pattern[str]` and `AGY_LOGIN_REFUSAL: str`
  - `REFUSALS["agy-login"] = AGY_LOGIN_REFUSAL`
  - `MCP_UNCHECKED` mentioning `agy's trust or login screen`
  - `DialogOutcome(..., screen: str | None = field(default=None, compare=False, repr=False))`
  - `recognize(screen: str, *, kind: str | None = None) -> tuple[str, tuple[str, ...] | None] | None`
  - `mcp_check(herdr, name: str, *, kind: str | None = None) -> DialogOutcome`
  - `_settle(herdr, name: str, *, kind: str | None = None) -> tuple[tuple[str, tuple[str, ...] | None] | None, bool, str | None]`
  - `resolve_startup_dialog(herdr, name: str, *, kind: str | None = None) -> DialogOutcome`
  - `screen_changed_materially(before: str, after: str) -> bool`

- [ ] **Step 1: Write failing unit tests in `tests/unit/test_dialogs.py`**

Add fixtures `AGY_LOGIN_METHOD`, `AGY_LOGIN_METHOD_CLIPPED`, `AGY_LOGIN_OAUTH`, `AGY_LOGIN_OAUTH_NARROW` (using the verbatim `agy 1.5.25` screens from the spec, including ANSI escapes and box-drawing wraps) and tests covering:
- `recognize()` returns `("agy-login", None)` for all four login fixtures (with `kind=None` and `kind="agy"`).
- `mcp_check()` and `resolve_startup_dialog()` return `DialogOutcome(resolved=False, refusal=AGY_LOGIN_REFUSAL)` without sending any keys, and `MCP_UNCHECKED` mentions `login`.
- `DialogOutcome.screen` holds the read screen on `mcp_check()` and `resolve_startup_dialog()` while `out == DialogOutcome(resolved=True)` still holds (`compare=False`).
- `kind` scoping: `recognize(AGY_LOGIN_METHOD, kind="claude")` is `None`; `recognize(AGY_TRUST_SCREEN, kind="codex")` and `recognize(AGY_TRUST_SCREEN, kind="opencode")` are `None`; `recognize(CLAUDE_TRUST_ON_NO, kind="agy")` is `None`; `recognize(MCP_MANY, kind="agy")` is `None`; `recognize(CLAUDE_ADD_DIR, kind="codex")` is `None`; `recognize("› 1. Trust and continue\n  2. Quit\n", kind="claude")` is `None`; `recognize("Do you trust the contents of this directory?\n", kind="agy")` is `None`; `mcp_check(h, "a", kind="codex")` on `MCP_MANY` returns `DialogOutcome(resolved=True)`.
- `screen_changed_materially(before, after)`:
  - `False` for identical screens, ANSI-only differences, `agy` healthy 5-line screen with 2 bottom lines updated (`> Auto mode: ...` + `• auto`), 1-line status tick, and blank `before` → normal idle banner.
  - `True` for `AGY_LOGIN_METHOD` → `AGY_LOGIN_OAUTH`, banner + 3-line unknown modal added below it, 1-line `"idle\n"` → `"other\n"`, and non-empty screen → empty screen.

- [ ] **Step 2: Run dialog tests to verify they fail**

Run: `python3 -m unittest tests/unit/test_dialogs.py -v`
Expected: FAIL (`ImportError` for `AGY_LOGIN_REFUSAL` / `screen_changed_materially`, unexpected keyword `kind`).

- [ ] **Step 3: Implement `dialogs.py` changes**

In `herdr_review/dialogs.py`:
- Import `field` from `dataclasses`.
- Define `AGY_LOGIN` and `AGY_LOGIN_REFUSAL` verbatim per spec section 1.1; add `"agy-login": AGY_LOGIN_REFUSAL` to `REFUSALS`; update `MCP_UNCHECKED` to say `agy's trust or login screen`.
- Add `screen: str | None = field(default=None, compare=False, repr=False)` to `DialogOutcome`.
- Add `*, kind: str | None = None` to `recognize`, `mcp_check`, `_settle`, `resolve_startup_dialog`; check `kind in (None, "claude")` for Claude rules, `kind in (None, "agy")` for `agy-trust` and `agy-login`, `kind in (None, "codex")` for `codex-trust`, and `kind in (None, "grok")` for `grok-trust`. Populate `screen=screen` on `DialogOutcome` returns when a screen was read.
- Implement `screen_changed_materially(before: str, after: str) -> bool`:
  Normalize each screen into `set` of non-empty lines after stripping `ANSI_ESCAPE`, `BOX_DRAWING`, collapsing `WHITESPACE`, and stripping whitespace. If `not before_set`, return `False`. Return `len(before_set & after_set) < len(before_set) / 2 or len(after_set - before_set) >= 3`.

- [ ] **Step 4: Run dialog tests to verify they pass**

Run: `python3 -m unittest tests/unit/test_dialogs.py -v`
Expected: PASS (all tests OK).

- [ ] **Step 5: Commit**

```bash
git add herdr_review/dialogs.py tests/unit/test_dialogs.py
git commit -m "feat(dialogs): refuse agy login screens, scope by kind, and detect material screen changes"
```

---

### Task 2: Wire `kind` scoping and stalled-prompt screen-change guard into `session.py` and `pool.py`

**Files:**
- Modify: `herdr_review/session.py:19,456-530`
- Modify: `herdr_review/pool.py:656-665`
- Test: `tests/unit/test_session.py`, `tests/unit/test_launch.py`, `tests/unit/test_runner_start.py`

**Interfaces:**
- Consumes: Task 1's `AGY_LOGIN_REFUSAL`, `DialogOutcome.screen`, `mcp_check(..., kind=...)`, `resolve_startup_dialog(..., kind=...)`, `screen_changed_materially(before, after)`.
- Produces:
  - `start_single_tab_agent()` passes `kind=spec["kind"]` and aborts without a second prompt if `screen_changed_materially(before_screen, again.screen)` is True after prompt #1 stalls.
  - `AgentPool._start_agent()` passes `kind=spec["kind"]` to `mcp_check()` and `resolve_startup_dialog()`.

- [ ] **Step 1: Write failing tests in `tests/unit/test_session.py`, `tests/unit/test_launch.py`, and `tests/unit/test_runner_start.py`**

- In `tests/unit/test_session.py`:
  - `test_start_single_tab_agent_refuses_agy_login_screens_without_prompting`: covers `AGY_LOGIN_METHOD` and `AGY_LOGIN_OAUTH` on both `agent_start` ok (`mcp_check`) and `agent_not_ready` (`resolve_startup_dialog`) for `kind="agy"` → raises `SessionError` containing `AGY_LOGIN_REFUSAL`, 0 `agent_prompt` calls, 0 `agent_send_keys` calls, phase `"aborted"`, tab left open.
  - `test_start_single_tab_agent_aborts_retry_when_screen_changes_materially`:
    - `agy-login` Screen #2 appearing after stall → aborts with `again.refusal`, 1 `agent_prompt` call.
    - Unknown wizard transition (e.g., `"Step 1\n> Option A\nOption B\n"` → `"Enter token:\ntoken...\n"`) after stall → raises `SessionError` with `"screen changed unexpectedly"` and `"no second prompt was sent"`, 1 `agent_prompt` call, phase `"aborted"`.
    - Healthy `agy` async 2-line update (`> Auto mode: ...` + `• auto` on a 5-line screen) after stall → retries once and succeeds (2 `agent_prompt` calls).
  - `test_start_single_tab_agent_scopes_dialogs_by_agent_kind`: `MCP_MANY` on `kind="codex"` does not trigger Claude MCP refusal; `AGY_LOGIN_METHOD` on `kind="claude"` does not trigger `agy-login` refusal.
- In `tests/unit/test_launch.py`:
  - `test_an_agy_orchestrator_on_a_login_screen_aborts_without_a_prompt`: launches with `agy-orch` on `AGY_LOGIN_METHOD` → raises `LaunchError` with `AGY_LOGIN_REFUSAL`, 0 `agent_prompt` / `agent_send_keys` calls, phase `"aborted"`.
- In `tests/unit/test_runner_start.py`:
  - Update the two legacy cross-kind fixtures so they test matching kinds:
    - Line 179 (`test_trust_dialog_resolved_then_prompted`): use `reviewers=("claude-opus",)` (matching `CLAUDE_TRUST_ON_NO`).
    - Line 480 (`test_an_mcp_dialog_herdr_calls_idle_fails_the_fixer_without_a_key`): build a run with `fixer="claude-opus"` (matching `MCP_MANY`).
  - Add `test_an_agy_reviewer_or_fixer_on_a_login_screen_fails_without_keys_or_prompt`: tests `AGY_LOGIN_METHOD` and `AGY_LOGIN_OAUTH` on an `agy` reviewer (`start_reviewers()`) and `agy` fixer (`start_fixer()`) → state `"failed"`, `reason == AGY_LOGIN_REFUSAL`, 0 keys, 0 prompts.

- [ ] **Step 2: Run targeted tests to verify they fail**

Run: `python3 -m unittest tests/unit/test_session.py tests/unit/test_launch.py tests/unit/test_runner_start.py -v`
Expected: FAIL on the new retry screen-change guard and kind-scoping tests.

- [ ] **Step 3: Update `herdr_review/session.py` and `herdr_review/pool.py`**

- In `herdr_review/session.py`:
  - Import `screen_changed_materially` from `.dialogs`.
  - Pass `kind=spec["kind"]` to `mcp_check()` (lines 462, 498) and `resolve_startup_dialog()` (line 466).
  - Capture `before_screen = outcome.screen if outcome is not None else None` before the first `agent_prompt`.
  - In the stalled-prompt block (after checking `again.refusal`, `not again.resolved`, and Codex startup update), if `before_screen is not None and again.screen is not None and screen_changed_materially(before_screen, again.screen)`, raise `SessionError` with the exact wording from spec section 1.2 (`"the first prompt stalled and the screen changed unexpectedly (an unknown dialog or menu may be open); no second prompt was sent."`, tab left open, run directory).
- In `herdr_review/pool.py`:
  - Pass `kind=spec["kind"]` to `mcp_check(self.herdr, name, kind=spec["kind"])` and `resolve_startup_dialog(self.herdr, name, kind=spec["kind"])` in `_start_agent()` (lines 660, 662).

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests/unit/test_session.py tests/unit/test_launch.py tests/unit/test_runner_start.py -v`
Expected: PASS (all tests OK).

- [ ] **Step 5: Commit**

```bash
git add herdr_review/session.py herdr_review/pool.py tests/unit/test_session.py tests/unit/test_launch.py tests/unit/test_runner_start.py
git commit -m "fix(startup): scope startup dialogs by kind and guard stalled-prompt retry on screen change"
```

---

### Task 3: Unquoted runner invocation (`runner_cmd`), working `agy.py` prefix rules, and prompt templates

**Files:**
- Modify: `herdr_review/render.py`
- Modify: `herdr_review/agy.py:130-144`
- Modify: `herdr_review/scope.py:92-186`
- Modify: `herdr_review/launch.py:257-286`
- Modify: `herdr_review/delegate.py:237-255`
- Modify: `herdr_review/design_review.py:292-304`
- Modify: `prompts/orchestrator.md`, `prompts/supervise-reviewers.md`, `prompts/agy-orchestrator.md`, `prompts/agy-delegate.md`, `prompts/agy.md`, `prompts/codex-delegate.md`, `prompts/delegate.md`, `prompts/design-caller.md`, `prompts/exclusive.md`, `prompts/fixer-commit-auto.md`, `prompts/fixer-commit-decision.md`
- Test: `tests/unit/test_agy.py`, `tests/unit/test_prompts.py`, `tests/unit/test_launch.py`, `tests/unit/test_delegate.py`, `tests/unit/test_design_review.py`

**Interfaces:**
- Consumes: none.
- Produces:
  - `herdr_review.render.runner_cmd(runner: Path | str) -> str` returning `shlex.quote(str(runner))`
  - `agy.orchestrator_rules(runner: Path | str) -> list[str]` emitting 3 `herdr agent ...` rules plus unquoted `command(<r> run)` and `command(<r> status)` iff `bool(r) and shlex.quote(r) == r`
  - `agy.delegate_rules(runner: Path | str) -> list[str]` emitting unquoted `command(<r> run {finish,fail,notify,phase})` iff `bool(r) and shlex.quote(r) == r`, else `[]`
  - All 11 templates render `{RUNNER}` unquoted for spaceless paths and single-quoted for paths with spaces/metacharacters.

- [ ] **Step 1: Update and add failing tests in `tests/unit/test_agy.py`, `tests/unit/test_prompts.py`, and `tests/unit/test_launch.py`**

- In `tests/unit/test_agy.py`:
  - Update `test_an_orchestrator_may_run_its_herdr_and_runner_commands_without_asking` to use a spaceless runner path (e.g. `root / "plugin" / "herdr-review"`) and assert `perms["allow"] == ["mcp(x/y)", "command(herdr agent read)", "command(herdr agent send-keys)", "command(herdr agent prompt)", f"command({r} run)", f"command({r} status)"]` with zero quoted `command("...")` entries.
  - Add `test_runner_paths_with_spaces_or_metacharacters_omit_broken_prefix_rules`: for `root / "plugin dir" / "herdr-review"` and `"/opt/a)b/herdr-review"`, `orchestrator_rules(p)` returns only the 3 `herdr agent ...` rules, `delegate_rules(p)` returns `[]`, and `agy.prepare(..., extra_allow=agy.delegate_rules(p))` leaves `permissions` untouched (no broken rules).
  - Update `test_delegate_rules_and_extra_allow_merge_permissions_without_orchestrator`: assert 4 unquoted rules for `/opt/hr/bin/herdr-review` (`len(rules) == 4`, no quoted rules), and test `agy.prepare()` merge with a spaceless runner.
- In `tests/unit/test_prompts.py`:
  - Update `render_orchestrator()` to pass `runner_cmd(values["RUNNER"])` when rendering `orchestrator.md`.
  - Update existing assertions from `f'"{runner}" ...'` / `'"/opt/hr/bin/herdr-review" ...'` to unquoted `f"{runner} ..."` / `"/opt/hr/bin/herdr-review ..."`, and assert `"do not add quotes around"` appears in `agy-orchestrator.md`, `agy-delegate.md`, and `design-caller.md`.
  - Add `test_runner_with_spaces_is_single_quoted_safely_in_prompts_and_herdr_agent_prompt`: for `runner = "/opt/my hr/bin/herdr-review"`, verify `supervision_rules()`, `exclusive_rules()`, `kind_rules("agy", "orchestrator", runner)`, `fixer_skeleton()`, and `render_orchestrator(RUNNER=runner)` produce valid `shlex.split` commands, and specifically parse the `herdr agent prompt <name> "..."` command from `supervise-reviewers.md:26` with `shlex.split()` to verify it parses cleanly with `'/opt/my hr/bin/herdr-review' exclusive -- <command>` inside the prompt string.
- In `tests/unit/test_launch.py`:
  - Update lines 115 and 281 from `f'"{self.runner}" ...'` to `f"{self.runner} ..."`.
  - In `test_agy_agents_get_session_settings_and_the_run_directory` (line 764), assert unquoted `command({self.runner} run)` and `command({self.runner} status)` are in `allow` (and no `command("..."` rule is present).

- [ ] **Step 2: Run targeted tests to verify they fail**

Run: `python3 -m unittest tests/unit/test_agy.py tests/unit/test_prompts.py tests/unit/test_launch.py -v`
Expected: FAIL (missing `runner_cmd`, quoted rules still emitted by `agy.py`, templates still quote `{RUNNER}`).

- [ ] **Step 3: Implement `render.py`, `agy.py`, `scope.py`, `launch.py`, `delegate.py`, `design_review.py`, and all 11 `prompts/*.md` templates**

- In `herdr_review/render.py`: add `def runner_cmd(runner: Path | str) -> str: return shlex.quote(str(runner))`.
- In `herdr_review/agy.py`: update `orchestrator_rules()` and `delegate_rules()` so `r = str(runner)` emits unquoted `command({r} ...)` rules only when `bool(r) and shlex.quote(r) == r` (no `f'"{runner}"'` rules).
- In `herdr_review/scope.py`, `herdr_review/launch.py`, `herdr_review/delegate.py`, `herdr_review/design_review.py`: pass `"RUNNER": runner_cmd(runner_path)` to every template render call (keep `run.json["runner"] = str(runner_path)` raw).
- In all 11 `prompts/*.md` files listed above: remove surrounding quotes from `"{RUNNER}"` (and `\"{RUNNER}\"` in `prompts/supervise-reviewers.md:26` → `{RUNNER}`). Add the explicit "do not add quotes around `{RUNNER}`" instruction in `prompts/agy-orchestrator.md`, `prompts/agy-delegate.md`, and `prompts/design-caller.md` line 25.

- [ ] **Step 4: Run prompt, agy, launch, delegate, and design-review tests**

Run: `python3 -m unittest tests/unit/test_agy.py tests/unit/test_prompts.py tests/unit/test_launch.py tests/unit/test_delegate.py tests/unit/test_design_review.py -v`
Expected: PASS (all tests OK).

- [ ] **Step 5: Commit**

```bash
git add herdr_review/render.py herdr_review/agy.py herdr_review/scope.py herdr_review/launch.py herdr_review/delegate.py herdr_review/design_review.py prompts/ tests/unit/test_agy.py tests/unit/test_prompts.py tests/unit/test_launch.py
git commit -m "fix(agy): unquote safe runner paths in prompts and prefix allow-rules"
```

---

### Task 4: Unquoted `<runner>` in skills and `agy` docs in `README.md`

**Files:**
- Modify: `skills/review/SKILL.md`
- Modify: `skills/design-review/SKILL.md`
- Modify: `skills/delegate/SKILL.md`
- Modify: `skills/auto-decide/SKILL.md`
- Modify: `README.md:148,288`
- Test: `tests/unit/test_plugin.py`

**Interfaces:**
- Consumes: Task 3's unquoted runner convention.
- Produces: skill contract test forbidding quoted `"<runner>"` in skill bash blocks; updated skills and `README.md` `agy` sections.

- [ ] **Step 1: Add failing contract tests in `tests/unit/test_plugin.py`**

In `test_sandbox_guidance_and_bash_blocks_forbid_shell_wrappers` (around line 231):
- Assert `'"<runner>"'` is not in any bash block (`self.assertNotIn('"<runner>"', block, ...)`).
- Assert each skill mentions not quoting `<runner>` (or quoting only if the path contains spaces).
In `DocsAgyContractTest`:
- Assert `README.md` documents `agy` login screen refusal.

- [ ] **Step 2: Run plugin tests to verify they fail**

Run: `python3 -m unittest tests/unit/test_plugin.py -v`
Expected: FAIL (`'"<runner>"'` found in skill bash blocks, `README.md` missing login refusal note).

- [ ] **Step 3: Update all four `skills/*/SKILL.md` files and `README.md`**

- In `skills/review/SKILL.md`, `skills/design-review/SKILL.md`, `skills/delegate/SKILL.md`, `skills/auto-decide/SKILL.md`:
  - Replace every `"<runner>"` with `<runner>` in bash blocks and inline commands.
  - In the runner-discovery / `BypassSandbox` lines: note to substitute `<runner>` without quotes (quote it only if the path contains spaces) and keep `without $(...), backticks, redirections, or quotes around <runner>` so `r"(?i)without\s+`?\$\("` continues to match.
  - In `skills/review/SKILL.md` (line 67), `skills/design-review/SKILL.md` (line 83), and `skills/delegate/SKILL.md` (line 80): note that `agy`'s login screen is also never answered alongside `agy`'s trust dialog.
- In `README.md`:
  - Under `**Antigravity CLI.**` (line 148): note that the runner also refuses `agy`'s login screen without typing into it, and emits runner commands unquoted for spaceless paths so `agy` prefix allow-rules match.
  - Under Troubleshooting (around line 288): add a bullet for `agy` failing with `"agy is not signed in and shows its login screen"` → sign in once by hand with `agy` in a terminal and retry.

- [ ] **Step 4: Run plugin tests to verify they pass (including `AGY_SKILL_MAX_BYTES`)**

Run: `python3 -m unittest tests/unit/test_plugin.py -v`
Expected: PASS (all tests OK).

- [ ] **Step 5: Commit**

```bash
git add skills/ README.md tests/unit/test_plugin.py
git commit -m "docs(skills): unquote runner path for agy prefix rules and note agy login refusal"
```

---

### Task 5: Refuse `collected` reviewers in `exclusive.py`, stop queue holder in `pool.collect_reviewers()`, and full verification

**Files:**
- Modify: `herdr_review/exclusive.py:340-365`
- Modify: `herdr_review/pool.py:1320-1343`
- Modify: `README.md:266`
- Test: `tests/unit/test_exclusive.py:481-492`, `tests/unit/test_runner_queue.py`

**Interfaces:**
- Consumes: existing `AgentPool._stop_queue_holder(agent=...)` and `exclusive._taken_off(where, agent)`.
- Produces:
  - `exclusive._taken_off()` returns `("already has its review collected", "review already collected")` when `state == "collected"`.
  - `AgentPool.collect_reviewers()` calls `self._stop_queue_holder(agent=n)` after `self._set_state(n, "collected", generation=generation)` succeeds in both collection branches.

- [ ] **Step 1: Update and add failing tests in `tests/unit/test_exclusive.py` and `tests/unit/test_runner_queue.py`**

- In `tests/unit/test_exclusive.py`:
  - Remove `"collected"` from `test_an_agent_still_in_its_run_or_an_unreadable_status_runs_the_command` (line 484).
  - Add `test_a_collected_reviewer_runs_nothing`: marks `"collected"`, runs `self.exclusive("--", "touch", str(marker))` → exit 1, marker missing, stderr contains `"herdr-review exclusive: hrtest-codex already has its review collected; nothing was run"`, `runner.log` contains `" exclusive: hrtest-codex refused: review already collected\n"`, queue free.
  - Add `test_a_reviewer_collected_while_waiting_runs_nothing_when_its_turn_comes`: starts wrapper while `"working"` against a held lock, waits for `"waiting —"`, calls `self.mark("collected")`, releases lock → exit 1, marker missing, stderr contains `"already has its review collected; nothing was run"`, queue free.
- In `tests/unit/test_runner_queue.py`:
  - Add `test_collect_stops_a_collected_reviewers_command_in_both_branches`:
    - Branch A (`done` → `collected` race): write `GOOD_REVIEW`, mark `"done"`, wrap `herdr_review.pool.check_review_file` so it spawns `self.holding(run_dir, "hrtest-codex")` right after `_observe` ran and returns `(True, "")`, call `r.collect()` → `"hrtest-codex"` in `out["collected"]`, `p.wait(timeout=30) == 143`, `queue_state(self.runs) == {"held": False}`, `runner.log` contains `"exclusive: stopped hrtest-codex: sleep 30"`.
    - Branch B (`failed` with valid file → `collected`): start `self.holding(run_dir, "hrtest-codex")` while `"working"`, set state to `"failed"` via `r.status.set_agent_state("hrtest-codex", "failed")` (bypassing `r.fail()`), write `GOOD_REVIEW`, call `r.collect()` → `"hrtest-codex"` in `out["collected"]`, `p.wait(timeout=30) == 143`, `queue_state(self.runs) == {"held": False}`.

- [ ] **Step 2: Run targeted tests to verify they fail**

Run: `python3 -m unittest tests/unit/test_exclusive.py tests/unit/test_runner_queue.py -v`
Expected: FAIL (`collected` still returns exit 0; `collect()` does not stop the queue holder).

- [ ] **Step 3: Implement changes in `herdr_review/exclusive.py`, `herdr_review/pool.py`, and `README.md`**

- In `herdr_review/exclusive.py`: add `if state == "collected": return "already has its review collected", "review already collected"` in `_taken_off()` and update its docstring.
- In `herdr_review/pool.py`: in `collect_reviewers()`, call `self._stop_queue_holder(agent=n)` immediately after `if self._set_state(n, "collected", generation=generation):` succeeds in both the `failed`/`gone` branch (line 1324) and the `idle`/`done`/`unknown` branch (line 1338).
- In `README.md` (line 266, Builds and tests bullet): note that collecting a reviewer also stops any lingering command it still holds in the queue, and `exclusive` refuses further commands once a reviewer is `collected`.

- [ ] **Step 4: Run targeted tests to verify they pass**

Run: `python3 -m unittest tests/unit/test_exclusive.py tests/unit/test_runner_queue.py tests/unit/test_runner_collect.py -v`
Expected: PASS (all tests OK).

- [ ] **Step 5: Commit**

```bash
git add herdr_review/exclusive.py herdr_review/pool.py README.md tests/unit/test_exclusive.py tests/unit/test_runner_queue.py
git commit -m "fix(exclusive): refuse collected reviewers and stop queue holder on collect"
```

- [ ] **Step 6: Full suite verification and temp-file cleanup**

Remove leftover `/tmp/agy-perm-test*.log` files created during investigation (`rm -f /tmp/agy-perm-test.log /tmp/agy-perm-test2.log /tmp/agy-perm-test3.log /tmp/agy-perm-test4.log`) and run the complete test suite:

Run: `tests/run.sh`
Expected: All unit tests and all bats tests PASS with exit code 0.
