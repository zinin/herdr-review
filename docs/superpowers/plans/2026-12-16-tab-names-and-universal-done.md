# Semantic Tab Naming & Universal `/herdr-review:done` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace random `run_id`-based herdr tab labels with concise semantic labels (showing model/profile only when multiple models run simultaneously, with collision disambiguation and `terminal_id` ownership verification) and turn `/herdr-review:done` into a modular universal skill supporting both code reviews and delegated plan executions.

**Architecture:** Centralize title sanitization, fallback derivation, label formatting, and collision disambiguation in `herdr_review/session.py`, add `tab_list` / `pane_get` (`terminal_id`) to `herdr_review/herdr.py` and `pool.py:_check_tab`, extend `prompts/delegate.md` and `herdr_review/report.py` / `cli.py` for delegate reports and `--kind any` lookup, and split `skills/done/` into a lean dispatcher (`SKILL.md`) plus kind-specific references (`references/review.md`, `references/delegate.md`) to stay well under Antigravity's 24,000-byte skill limit.

**Tech Stack:** Python 3.11+ (`unittest`), Bash (`bats`), YAML/JSON, Agent Skills Markdown (`agy plugin validate --strict`).

**Spec:** `docs/superpowers/specs/2026-12-15-tab-names-and-universal-done-design.md`

## Global Constraints

- `skills/<name>/SKILL.md` bodies must stay strictly under `24_000` UTF-8 bytes (`AGY_SKILL_MAX_BYTES`) and pass `agy plugin validate --strict`.
- All skills and `skills/done/references/*.md` bash blocks must preserve multi-host sandbox hygiene (`BypassSandbox: true`, no `$(...)`, no backticks, no quotes around `<runner>`, no shell redirections, `git -C "<repo>"` on every git command in `/done`, no direct `herdr` calls or `--force` in `/done`).
- Bare `herdr-review report`, `status`, and `close` without `--kind` remain `review`-only (`latest`), and `close` continues refusing implicit delegate closes unless `--kind delegate` or an explicit `<run_dir>` is given.
- Legacy runs on disk (without `tab_title`, `tab_label`, `terminal_id`, `uncommitted`, or `report.md`) must keep working cleanly via legacy `<tab_prefix>-<run_id>:` fallback.
- Non-git workspaces remain supported in `delegate`, `design-review`, `status`, `report --kind any`, `close`, and `/done` (for `delegate`).
- Never edit files, run `run finish`, revert/restore, or commit in `/done` before explicit user confirmation; keep strict live-`git status` protection with only the tightly-scoped `git -C "<repo>" restore --worktree --source=<commit>^ -- <path>` exception for committed deletions of missing files.
- Never auto-close delegated tabs on `run finish` (`spec.auto_close_allowed` stays `False`).

## Review Focus

1. **Collision with a suffixed live tab label:** A live tab labelled `"dl: msk1-backup ❓"` must count as a collision against a newly launched `"dl: msk1-backup"` (stripping `KNOWN_TAB_SUFFIXES` before comparison), disambiguating to `<title>/<repo>` for a different repo or `<title> #2` for the same repo, and propagating the disambiguated title to notifications. *(Pinned in Task 2 & Task 3)*
2. **Reused `tab_id` with identical `tab_label` but different `terminal_id`:** After a herdr restart where `w1:t2` now holds another run's tab with the exact same label `"dl: auth-retry ✓"`, `_check_tab` must check `pane_get(pane).terminal_id` and return `"foreign"` (`left_open`), while a legacy run without recorded `terminal_id` still closes cleanly. *(Pinned in Task 3)*
3. **Symlinked `<run_dir>/docs/` or `<run_dir>/docs/<role>.md` in `report`:** `build_report_index` must ignore symlinks (`artifacts.<role>` is `None`) and `read_artifact` must raise `RunnerError` without following the symlink outside `<run_dir>`. *(Pinned in Task 4)*
4. **Unclosed idle `delegated` run alongside a newer closed `review` (and dangling `latest` symlinks) in `report --kind any`:** The unclosed `delegated` run must be selected rather than shadowed by the newer closed `review`, and a broken/dangling symlink on one kind must not crash `--kind any` when the other kind resolves cleanly. *(Pinned in Task 5)*
5. **`/done` safety on resumed `finished` delegates and self-tab invocation:** `cmd_status` must overlay live state on unclosed `finished` delegates (`state: "working"`), `report --json` must set `caller_is_run_tab: true` only when `HERDR_TAB_ID` matches a tab in the same herdr session (`false` in another session), and `test_plugin.py` must enforce `< 24_000` bytes on `skills/done/SKILL.md` and bash-block hygiene on `skills/done/references/*.md`. *(Pinned in Task 3, Task 4 & Task 6)*

## File Structure

- `herdr_review/herdr.py` — add `tab_list()` and `pane_get(pane)` client methods.
- `tests/unit/fakeherdr.py`, `tests/fake-herdr/herdr` — add `tab_list`, `pane_get`, and `root_pane.terminal_id` support for unit and bats tests.
- `herdr_review/session.py` — add tab-title sanitization, fallback derivation, formatting, active-label collection, collision disambiguation, `on_tab_created` callback with `terminal_id` in `start_single_tab_agent`, and `tab_title` in `unfinished_runs`.
- `herdr_review/exclusive.py` — carry optional `tab_title` from `run.json` into `Where`, holder JSON, and `holder_state()`.
- `herdr_review/pool.py`, `herdr_review/runner.py`, `herdr_review/launch.py`, `herdr_review/delegate.py`, `herdr_review/design_review.py` — wire `--title` / `tab_title` / `tab_label` / `terminal_id`, `DelegateWorkflow._label`, `_check_tab` dual check, `launch_delegate` `uncommitted` snapshot, and `tab_title` in notifications.
- `herdr_review/report.py` — expose `tab_title`, `mode`, `skill`, sanitized `docs`, `caller_is_run_tab`, and `artifacts.{handoff, design, context, instructions}` + `docs/plan.*` fallback for `plan`; add `resolve_any_candidates` / ambiguity payload helper.
- `herdr_review/cli.py` — add `--title` to `launch`/`delegate`/`design-review`, `--kind any` to `report`, `caller_is_run_tab` wiring, `cmd_status` live overlay on unclosed `finished` delegates, and `tab_title`/`tab_label` formatting in `queue_line` / summaries.
- `prompts/delegate.md` — write `{RUN_DIR}/report.md` before `run finish` (with non-blocking fallback if write fails).
- `skills/done/SKILL.md` — lean universal dispatcher + shared Steps 5–6 (`< 24_000` bytes).
- `skills/done/references/review.md` — code-review phase gate, artifact/git audit, safe close, 3-part Russian summary.
- `skills/done/references/delegate.md` — delegate phase gate (incl. `delegated` & `finished` live checks, `gone` precedence, `run finish` race re-check), report/git/plan audit, commit attribution, safe close, 3-part Russian summary.
- `skills/delegate/SKILL.md`, `skills/review/SKILL.md`, `skills/design-review/SKILL.md` — `--title` passing, updated tab-label docs, `/herdr-review:done` cross-link in `delegate`.
- `README.md`, `tests/SMOKE.md` — user docs, multi-host upgrade warning, smoke checklist.
- `tests/unit/test_*.py`, `tests/bats/*.bats` — unit, contract, and bats tests covering every component.

---

### Task 1: Herdr client `tab_list` / `pane_get` and test fakes

**Files:**
- Modify: `herdr_review/herdr.py:130-145`
- Modify: `tests/unit/fakeherdr.py:12-55,113-160`
- Modify: `tests/fake-herdr/herdr:49-96`
- Test: `tests/unit/test_herdr.py`

**Interfaces:**
- Consumes: existing `Herdr.run(*args, text_output=False, timeout=None) -> HerdrResult`
- Produces:
  - `Herdr.tab_list(self) -> HerdrResult` (runs `herdr tab list`, timeout 30)
  - `Herdr.pane_get(self, pane: str) -> HerdrResult` (runs `herdr pane get <pane>`, timeout 30)
  - `FakeHerdr.tab_list()`, `FakeHerdr.pane_get(pane)`, `FakeHerdr.pane_terminals: dict[str, str]`, `FakeHerdr.tab_create(...)` returning `root_pane.terminal_id`
  - `tests/fake-herdr/herdr` supporting `tab list`, `pane get`, `root_pane.terminal_id`, and `scenario["terminals"]` overrides

- [ ] **Step 1: Write failing tests in `tests/unit/test_herdr.py`**

Add tests to `HerdrClientTest`:

```python
def test_tab_list_and_pane_get(self):
    tabs_json = '{"id":"cli:tab:list","result":{"tabs":[{"tab_id":"w1:t2","label":"dl: demo","workspace_id":"w1"}],"type":"tab_list"}}'
    with mock.patch("subprocess.run", return_value=completed(0, tabs_json)) as run:
        r = self.client.tab_list()
    self.assertEqual(run.call_args.args[0], ["herdr-fake", "tab", "list"])
    self.assertTrue(r.ok)
    self.assertEqual(r.result["tabs"][0]["label"], "dl: demo")

    pane_json = '{"id":"cli:pane:get","result":{"pane":{"pane_id":"w1:p2","tab_id":"w1:t2","terminal_id":"term_abc123"},"type":"pane_info"}}'
    with mock.patch("subprocess.run", return_value=completed(0, pane_json)) as run:
        r = self.client.pane_get("w1:p2")
    self.assertEqual(run.call_args.args[0], ["herdr-fake", "pane", "get", "w1:p2"])
    self.assertTrue(r.ok)
    self.assertEqual(r.result["pane"]["terminal_id"], "term_abc123")

    missing = '{"error":{"code":"pane_not_found","message":"pane w9:p9 not found"},"id":"cli:pane:get"}'
    with mock.patch("subprocess.run", return_value=completed(1, "", missing)):
        r = self.client.pane_get("w9:p9")
    self.assertEqual((r.ok, r.error_code), (False, "pane_not_found"))
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest tests.unit.test_herdr.HerdrClientTest.test_tab_list_and_pane_get -v`
Expected: FAIL with `AttributeError: 'Herdr' object has no attribute 'tab_list'`

- [ ] **Step 3: Implement `Herdr.tab_list` and `Herdr.pane_get` in `herdr_review/herdr.py` and update test fakes**

- In `herdr_review/herdr.py`:
  - `def tab_list(self) -> HerdrResult:` returning `self.run("tab", "list", timeout=30)`
  - `def pane_get(self, pane: str) -> HerdrResult:` returning `self.run("pane", "get", pane, timeout=30)`
- In `tests/unit/fakeherdr.py`:
  - Track `self.pane_terminals: dict[str, str] = {}` and `self.pane_tabs: dict[str, str] = {}` (plus `self.tab_list_error: tuple[str, str] | None = None`, `self.pane_get_errors: dict[str, tuple[str, str]] = {}`).
  - In `tab_create`: generate `tid = f"term_fake_{self.pane_counter}"`, record `self.pane_terminals[pane_id] = tid`, `self.pane_tabs[pane_id] = tab_id`, and include `"terminal_id": tid` in `root_pane`.
  - In `tab_close`: remove `pane_terminals` / `pane_tabs` entries belonging to the closed tab.
  - Add `tab_list(self)` returning `{"type": "tab_list", "tabs": [{"tab_id": t, "label": lbl, "workspace_id": "w1"} for t, lbl in self.tab_labels.items()]}` (or error when `tab_list_error` is set).
  - Add `pane_get(self, pane)` returning `{"type": "pane_info", "pane": {"pane_id": pane, "tab_id": self.pane_tabs.get(pane), "terminal_id": self.pane_terminals[pane]}}` when present (or `pane_not_found`, or `pane_get_errors[pane]`).
- In `tests/fake-herdr/herdr`:
  - Track `state.setdefault("terminals", {})` and `state.setdefault("pane_tabs", {})`; emit `"terminal_id": f"term_fake_{state['panes']}"` in `tab create` `root_pane`.
  - Handle `["tab", "list"]` returning open tabs from `labels` (applying `scenario.get("labels")` overrides).
  - Handle `["pane", "get"]` returning `terminal_id` (applying `scenario.get("terminals")` overrides, else `pane_not_found` if absent).
  - On `["tab", "close"]`, remove panes mapped to the closed tab from `terminals`/`pane_tabs`.

- [ ] **Step 4: Run unit tests to verify**

Run: `python3 -m unittest tests.unit.test_herdr -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add herdr_review/herdr.py tests/unit/fakeherdr.py tests/fake-herdr/herdr tests/unit/test_herdr.py
git commit -m "feat(herdr): add tab_list and pane_get with terminal_id in test fakes"
```

---

### Task 2: Tab title sanitization, fallback derivation, formatting, collision disambiguation, and queue/warning titles

**Files:**
- Modify: `herdr_review/session.py:24-85,304-333`
- Modify: `herdr_review/exclusive.py:66-96,215-258,660-715`
- Test: `tests/unit/test_session.py`, `tests/unit/test_exclusive.py`

**Interfaces:**
- Consumes: `Herdr.tab_list()` (Task 1), `session.RUN_KINDS`, `session.spec_for`
- Produces in `herdr_review/session.py`:
  - `SINGLE_TAB_TITLE_MAX: int = 24`, `MULTI_TAB_TITLE_MAX: int = 18`
  - `KNOWN_TAB_SUFFIXES: tuple[str, ...] = ("", " ⏳", " ✓", " ✗", " ❓")`
  - `title_max_len(run_kind: str, multi_model: bool = True) -> int` (`SINGLE_TAB_TITLE_MAX` for `delegate` or single-reviewer `design-review`, else `MULTI_TAB_TITLE_MAX`)
  - `matches_herdr_session(run_json: Mapping | None, environ: Mapping[str, str]) -> bool` (shared session check matching `herdr_socket_path` / `herdr_session` against `environ`)
  - `sanitize_tab_title(raw: str | None, *, max_len: int) -> str | None`
  - `strip_tab_suffix(label: str) -> str`
  - `derive_tab_title(run_kind: str, *, explicit_title: str | None = None, plan_path: str | Path | None = None, design_path: str | Path | None = None, draft_path: str | Path | None = None, branch: str | None = None, description: str | None = None, workdir: Path, run_id: str, multi_model: bool = True) -> str`
  - `format_tab_label(run_kind: str, tab_title: str | None, *, run_id: str, tab_prefix: str, role: str, profile: str | None = None, multi_model: bool = True) -> str`
  - `collect_active_tab_labels(herdr: Herdr, runs_dir: Path, environ: Mapping[str, str]) -> set[str]`
  - `disambiguate_tab_title(run_kind: str, tab_title: str, *, active_labels: set[str], workdir: Path, run_id: str, tab_prefix: str, roles_profiles: Sequence[tuple[str, str | None]], multi_model: bool = True) -> str`
  - `unfinished_runs(project_dir: Path) -> list[str]` (appends ` [<tab_title>]` after dir name when `run.json` has non-empty `tab_title`)
- Produces in `herdr_review/exclusive.py`:
  - `Where.tab_title: str | None = None`
  - `holder` JSON and `holder_state()` include optional `"tab_title"`

- [ ] **Step 1: Write failing tests in `tests/unit/test_session.py` and `tests/unit/test_exclusive.py`**

Add tests in `tests/unit/test_session.py`:
- `test_sanitize_tab_title_rules`: strips control chars, `:`, status emojis (`⏳✓✗❓`, `\ufe0f`), collapses whitespace, rejects empty/punctuation-only/`"------"` (`isalnum` required), trims cleanly at word/hyphen boundary when >= 60% of `max_len` else hard-cuts without trailing punctuation/hyphens, preserves Cyrillic (`"имена вкладок"`).
- `test_derive_tab_title_fallback_orders_and_filters`:
  - `delegate`: strips `YYYY-MM-DD-` and `-implementation-plan`/`-plan` from plan stem (`2026-12-15-tab-names-plan.md` → `"tab-names"`); skips generic `"plan.md"` and `"herdr-review-draft-abc123.md"`; falls back to design stem → non-generic branch (strips `feat/`/`fix/`, skips `master`/`main`/`develop`/`HEAD`) → `Path(workdir).name` (Cyrillic `"проект-ебп"` preserved, NOT `"------"`) → `run_id`.
  - `design-review`: skips `herdr-review-draft-1234.md` so random draft ID never leaks into tab; uses `SINGLE_TAB_TITLE_MAX` (24) when `multi_model=False` and `MULTI_TAB_TITLE_MAX` (18) when `multi_model=True`.
  - `review`: branch → file-backed plan stem (ignores free-text `--plan`) → first words of description (ignores `"(not provided)"`) → `Path(workdir).name` → `run_id`.
- `test_format_tab_label_all_kinds_and_legacy`:
  - `delegate` → `"dl: tab-names"`
  - `design-review` `multi_model=False` → `"dr: tab-names"`, `multi_model=True` → `"dr tab-names: codex"`
  - `review` → `"rv tab-names: orch"`, `"rv tab-names: codex"`, `"rv tab-names: fixer"`
  - `tab_title=None` (legacy) → `"dl-dl0001: codex"`, `"rv-hr0001: orch"`, `"dr-dr0001: codex"`.
- `test_collision_disambiguation_with_suffixed_tabs_and_unclosed_runs` *(pins Review Focus #1)*:
  - Live `FakeHerdr` tab `"dl: msk1-backup ❓"` (with suffix!) collected via `collect_active_tab_labels` normalizes to `"dl: msk1-backup"`.
  - First collision in another repo `Path("/opt/repo-b")` produces `"msk1-backup/repo-b"` (`"dl: msk1-backup/repo-b"`).
  - When `"dl: msk1-backup/repo-b"` is also active (same repo second run), produces `"msk1-backup #2"`, then `"msk1-backup #3"`, each fitting `max_len`.
  - Unclosed run on disk with `closed_at: None` in same `herdr_session` contributes its `tab_label` even if `herdr.tab_list()` fails; closed runs (`closed_at` set) and different-session runs are ignored.
- `test_unfinished_runs_includes_tab_title_when_present`: run with `tab_title: "auth-retry"` formats as `"a delegation is still running: 20261216-000000-dl0001 [auth-retry] (delegated)"`; legacy run without `tab_title` stays unchanged.

Add test in `tests/unit/test_exclusive.py`:
- `test_holder_state_and_locate_carry_tab_title`: `locate()` reads `tab_title` from `run.json` into `Where.tab_title`, `run()` writes it into the holder file, and `holder_state()` returns `"tab_title"` (`None` for legacy runs without it).

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_session tests.unit.test_exclusive -v`
Expected: FAIL with `ImportError` / missing attributes

- [ ] **Step 3: Implement title helpers in `herdr_review/session.py` and `tab_title` support in `herdr_review/exclusive.py`**

- Implement the exact functions listed under **Produces** in `herdr_review/session.py` following Spec §5.2–5.4:
  - `_GENERIC_STEMS = {"plan", "design", "spec", "draft", "readme", "notes", "context", "instructions", "untitled"}`
  - `_GENERIC_BRANCHES = {"master", "main", "develop", "dev", "head"}`
  - `_BRANCH_PREFIX_RE = re.compile(r"^(?:feat|feature|fix|bugfix|hotfix|chore|refactor|docs|task|wip)/", re.I)`
  - `_DATE_PREFIX_RE = re.compile(r"^(?:\d{4}-\d{2}-\d{2}-|\d{8}-)")`
  - `_ROLE_SUFFIX_RE = re.compile(r"(?:-(?:implementation-plan|plan|design|spec|draft|notes))+$", re.I)`
  - Reject any stem starting with `herdr-review-` (case-insensitive) in `_stem_title`.
  - `collect_active_tab_labels`: calls `herdr.tab_list()` (ignoring errors gracefully), strips `KNOWN_TAB_SUFFIXES` from each tab's `label`, and also scans `<runs_dir>/*/*/` for unclosed runs (`status.json` with `closed_at is None`) where `matches_herdr_session(run_json, environ)` is `True`, collecting `orchestrator.tab_label` and `agents[*].tab_label`.
  - `disambiguate_tab_title`: uses `max_len = title_max_len(run_kind, multi_model)` and builds proposed labels via `format_tab_label` for every `(role, profile)` in `roles_profiles`; if none is in `active_labels`, returns `tab_title` unchanged. Otherwise tries `<trimmed_title>/<repo_short>` (fitting `max_len`), then `<trimmed_title> #2`, `#3`, … (fitting `max_len`) until no proposed label is in `active_labels`.
  - Update `unfinished_run_entries` / `unfinished_runs` so `unfinished_runs` inserts ` [<tab_title>]` when `run.json` has a non-empty `tab_title` (keeping `unfinished_run_entries` 3-tuple compatible or reading `tab_title` beside it).
- In `herdr_review/exclusive.py`:
  - Add `tab_title: str | None = None` to `Where`, populate from `_run_json(run_dir).get("tab_title")` in `locate()`, include `"tab_title": where.tab_title` when writing holder JSON, and return `"tab_title": h.get("tab_title")` in `holder_state()`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.unit.test_session tests.unit.test_exclusive -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add herdr_review/session.py herdr_review/exclusive.py tests/unit/test_session.py tests/unit/test_exclusive.py
git commit -m "feat(session): add semantic tab title derivation, collision disambiguation, and queue titles"
```

---

### Task 3: Wire semantic tab labels, `terminal_id` ownership, `--title`, delegate `uncommitted`, and live `finished` status across workflows and CLI

**Files:**
- Modify: `herdr_review/session.py:423-460`
- Modify: `herdr_review/pool.py:342-368,412-436,793-805,1465-1481`
- Modify: `herdr_review/runner.py:48-115`
- Modify: `herdr_review/launch.py:59-73,170-237,285-370`
- Modify: `herdr_review/delegate.py:64-75,133-270,295-432,476-525`
- Modify: `herdr_review/design_review.py:45-57,190-260,305-355,450-470`
- Modify: `herdr_review/cli.py:72-115,355-558`
- Test: `tests/unit/test_launch.py`, `tests/unit/test_delegate.py`, `tests/unit/test_design_review.py`, `tests/unit/test_runner_start.py`, `tests/unit/test_runner_close.py`, `tests/unit/test_cli.py`, `tests/bats/launch.bats`, `tests/bats/run.bats`, `tests/bats/delegate.bats`, `tests/bats/design_review.bats`

**Interfaces:**
- Consumes: Task 1 (`Herdr.tab_list`, `Herdr.pane_get`, `FakeHerdr` `terminal_id`), Task 2 (`derive_tab_title`, `disambiguate_tab_title`, `collect_active_tab_labels`, `format_tab_label`, `KNOWN_TAB_SUFFIXES`)
- Produces:
  - `start_single_tab_agent(..., status_record_cb=None, on_tab_created=None)` — passes `(tab_id, pane_id, terminal_id)` to `on_tab_created` when supplied (keeping `status_record_cb(tab_id, pane_id)` compatible for legacy tests)
  - `LaunchOptions.title`, `DelegateOptions.title`, `DesignReviewOptions.title` + `--title` CLI flag on `launch`, `delegate`, `design-review`
  - `run.json` & `status.json`: `"tab_title"` (all 3 kinds), `"uncommitted"` (added to `delegate` `run.json`), `"tab_label"` & `"terminal_id"` on `orchestrator` and every `agents[name]`
  - `AgentPool._check_tab` dual verification (label + `terminal_id`, with legacy fallback)
  - `DelegateWorkflow._label` and `_relabel_worker` using `tab_label` / `format_tab_label`
  - `cmd_status` live overlay on `delegate` when `closed_at is None` and `phase in ("delegated", "finished")`
  - `cli.queue_line` rendering `tab_title` alongside `run_id` when present; `cmd_launch`/`cmd_delegate`/`cmd_status` surfacing `tab_label`/`tab_title`

- [ ] **Step 1: Write failing tests covering the new tab-naming, ownership, notification, `uncommitted`, and live-status contracts**

Add targeted unit tests before changing production code:
- `tests/unit/test_launch.py`:
  - `test_launch_uses_semantic_tab_title_and_explicit_title_flag`: verifies default fallback from branch (`feat/x` → `"rv x: orch"`), explicit `LaunchOptions(title="auth retry")` → `"rv auth retry: orch"`, `run.json`/`status.json` carry `tab_title`, `orchestrator` carries `tab_label` and `terminal_id`, JSON returns `tab_title` and `tab_label`.
- `tests/unit/test_delegate.py`:
  - `test_delegate_semantic_tab_label_finish_and_close_roundtrip`: launches with plan `2026-12-15-tab-names-plan.md`, verifies initial label `"dl: tab-names"` (no profile!), `notify --sound request` → `"dl: tab-names ❓"`, `phase delegated` → `"dl: tab-names"`, `finish()` → `"dl: tab-names ✓"` and notification `"tab-names (codex): готово, коммитов …"`, `close()` closes cleanly (`closed: ["w1:t2"]`, `left_open: []`), and `run.json` records initial `uncommitted` snapshot (`None` in non-git).
  - `test_delegate_collision_disambiguates_and_notifies_with_disambiguated_title` *(pins Review Focus #1)*: second concurrent launch with same plan in another repo gets `"dl: tab-names/repo2"` and notification uses `"tab-names/repo2"`.
- `tests/unit/test_design_review.py`:
  - `test_design_review_single_vs_multi_reviewer_tab_labels`: 1 usable reviewer → `"dr: <title>"` (no profile); 2 usable reviewers → `"dr <title>: claude-opus"`, `"dr <title>: codex"`; finish notification uses `tab_title`.
- `tests/unit/test_runner_close.py`:
  - `test_close_refuses_reused_tab_with_same_label_when_terminal_id_differs` *(pins Review Focus #2)*: run with `tab_label: "dl: auth-retry"` and `terminal_id: "term_old"`, `FakeHerdr` has matching label `"dl: auth-retry ✓"` on `w1:t2` but `pane_terminals["w1:p2"] = "term_new"` → `close()` returns `left_open: ["w1:t2"]`, `closed: []`.
  - `test_close_refuses_user_renamed_tab_even_when_terminal_id_matches`: matching `terminal_id`, tab renamed to `"my-shell"` → `left_open`.
  - `test_close_handles_legacy_run_without_tab_label_or_terminal_id`: legacy `rv-hrtest: orch` still closes cleanly.
- `tests/unit/test_cli.py`:
  - `test_title_flag_parsed_on_launch_delegate_and_design_review`
  - `test_status_overlays_live_state_on_finished_unclosed_delegate` *(pins Review Focus #5)*: `phase == "finished"`, `closed_at is None`, live `herdr` reports `"working"` → `status --kind delegate --json` returns `state: "working"`; once `closed_at` is set, no live overlay is performed.
  - `test_queue_line_shows_tab_title_when_present`: `queue_line` renders `прогон hr1234 · tab-names` when `tab_title` is set and stays unchanged when absent.

- [ ] **Step 2: Run new tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_launch tests.unit.test_delegate tests.unit.test_design_review tests.unit.test_runner_close tests.unit.test_cli -v`
Expected: FAIL on the new assertions

- [ ] **Step 3: Implement wiring across `session.py`, `pool.py`, `runner.py`, `launch.py`, `delegate.py`, `design_review.py`, and `cli.py`**

- `herdr_review/session.py`: update `start_single_tab_agent` to extract `terminal_id = r.result["root_pane"].get("terminal_id")` (when `isinstance(..., str)`) and call `on_tab_created(tab_id, pane_id, terminal_id)` if provided, else `status_record_cb(tab_id, pane_id)`.
- `herdr_review/launch.py`: add `title: str | None = None` to `LaunchOptions`; derive & disambiguate `tab_title` against `collect_active_tab_labels(herdr, runs_dir, environ)` (for roles orchestrator, reviewers, fixer); store `"tab_title"` in `run.json` and `status.json`; compute orchestrator `base_label = format_tab_label("review", tab_title, ...)` and store `tab_label` and `terminal_id` on `status.data["orchestrator"]`; include `tab_title` and `tab_label` in return dict.
- `herdr_review/delegate.py`: add `title: str | None = None` to `DelegateOptions`; capture `uncommitted = gitutil.status_lines(workdir) if is_git else None` in `run.json`; derive & disambiguate `tab_title` (`multi_model=False`); store `"tab_title"` in `run.json` and `status.json`, and `tab_label` + `terminal_id` on delegate agent; update `DelegateWorkflow._label` and `_relabel_worker` to use `a.get("tab_label") or format_tab_label(...)`; use `tag = self.run.get("tab_title") or self.run_id` in `finish()` and `fail()` notifications; include `tab_title` and `tab_label` in launch return dict.
- `herdr_review/design_review.py`: add `title: str | None = None` to `DesignReviewOptions`; compute `multi_model = len(usable) > 1`; derive & disambiguate `tab_title`; store `"tab_title"` in `run.json` and `status.json`; use `tag = self.run.get("tab_title") or self.run_id` in `finish()` notification; include `tab_title` in prepare return dict.
- `herdr_review/pool.py` & `herdr_review/runner.py`:
  - Delegate `AgentPool._matches_session` to `session.matches_herdr_session(self.run, environ)` so session matching stays single-source across `pool.py`, `session.py`, and `cli.py`.
  - `_base_label(name)` helper reads `a.get("tab_label")` or computes via `format_tab_label(self.run_kind, self.run.get("tab_title"), run_id=self.run_id, tab_prefix=self.spec.tab_prefix, role=a.get("role") or "reviewer", profile=a.get("profile"), multi_model=len(self.run.get("reviewers") or []) > 1)`.
  - `_place_tabs`, `start_reviewers_pool` (grid), and `Runner.start_fixer` compute `base_label` via `format_tab_label`, pass it to `tab_create`, and persist `tab_label` + `terminal_id` (from `root_pane.get("terminal_id")` on `tab_create`) in `status.add_agent(...)`.
  - `_label`, `_relabel_orch`, and `Runner.finish` notification use `tab_label` / `tab_title` (with legacy fallback).
  - `_check_tab(tab, who, *, what="left open")`: look up recorded entry (`orchestrator` or agent with `tab == tab`), check `tab_get(tab)` label against `{expected_base + s for s in KNOWN_TAB_SUFFIXES}` (or legacy `f"{self.spec.tab_prefix}-{self.run_id}:"` when `expected_base` absent), and when `expected_tid` + `expected_pane` are recorded, also verify `herdr.pane_get(expected_pane)` returns `terminal_id == expected_tid` (`not_found` → `"gone"`, mismatch → `"foreign"`, error → error string).
- `herdr_review/cli.py`:
  - Add `--title` to `launch`, `delegate`, `design-review` parsers and pass through to options.
  - Print `tab_label` in `cmd_launch` / `cmd_delegate` summaries and `title: <tab_title>` in `cmd_status` when present.
  - Update `queue_line` to append ` · <tab_title>` inside `(прогон <run_id> · <tab_title>)` when `state.get("tab_title")` is non-empty.
  - In `cmd_status`, run the `DelegateWorkflow.live_agent_view` overlay when `run_kind == "delegate" and data.get("closed_at") is None and data.get("phase") in ("delegated", "finished")`.
- Update existing hardcoded `rv-<id>:` / `dl-<id>:` / `dr-<id>:` assertions in `tests/unit/test_launch.py`, `tests/unit/test_delegate.py`, `tests/unit/test_design_review.py`, `tests/unit/test_runner_start.py`, and `tests/bats/{launch,run,delegate,design_review}.bats` to match the new semantic format (keeping dedicated legacy-run assertions intact).

- [ ] **Step 4: Run full unit and bats suites**

Run: `tests/run.sh`
Expected: PASS (all unit tests and bats tests green)

- [ ] **Step 5: Commit**

```bash
git add herdr_review/session.py herdr_review/pool.py herdr_review/runner.py herdr_review/launch.py herdr_review/delegate.py herdr_review/design_review.py herdr_review/cli.py tests/unit/ tests/bats/
git commit -m "feat(tabs): wire semantic tab names, terminal_id ownership, and delegate live status"
```

---

### Task 4: Delegate `report.md` prompt contract and `report.py` delegate metadata & staged artifacts

**Files:**
- Modify: `prompts/delegate.md:59-70`
- Modify: `herdr_review/report.py:25-33,189-203,295-475`
- Modify: `herdr_review/cli.py:122-135,560-587`
- Test: `tests/unit/test_prompts.py`, `tests/unit/test_report.py`

**Interfaces:**
- Consumes: Task 3 (`run.json` `tab_title`, `uncommitted`, `docs`, `mode`, `skill`, `herdr_session`/`herdr_socket_path`)
- Produces:
  - Updated `prompts/delegate.md` Section 5 (writes `{RUN_DIR}/report.md` before `run finish`, with explicit non-blocking fallback if write fails)
  - `report.build_report_index(run_dir: Path, status: RunStatus, run_json: Mapping | None, *, caller_tab: str | None = None, same_session: bool = False) -> dict` exposing `tab_title`, `mode`, `skill`, sanitized `docs`, `caller_is_run_tab: bool`, and `artifacts.{handoff, plan, design, context, instructions}`
  - `report.read_artifact(...)` supporting selectors `"handoff"`, `"design"`, `"context"`, `"instructions"`, and `"plan"` (checking `plan/` first, then `docs/plan.*`)

- [ ] **Step 1: Write failing tests in `tests/unit/test_prompts.py` and `tests/unit/test_report.py`**

Add tests in `tests/unit/test_prompts.py`:
- `test_delegate_prompt_writes_report_before_finish_with_non_blocking_fallback`: asserts rendered `prompts/delegate.md` instructs writing `{RUN_DIR}/report.md` before `{RUNNER} run finish --run "{RUN_DIR}"` with sections for implemented tasks, commits, verification, decisions/deferred minors, and uncommitted files — AND explicitly states that if writing `report.md` fails or is blocked, still run `run finish` and print the summary in the tab.

Add tests in `tests/unit/test_report.py`:
- `test_delegate_report_index_exposes_metadata_sanitized_docs_and_staged_artifacts`: builds a delegate run with `report.md`, `handoff.md`, `docs/plan.md`, `docs/design.md`, `docs/context.md`, `docs/instructions.md`, `mode`, `skill`, `tab_title`, `uncommitted`; verifies `build_report_index` exposes `tab_title`, `mode`, `skill`, sanitized `docs` (without `env`/`args`/`path` leaks), `artifacts.{report, handoff, plan, design, context, instructions}`, and `read_artifact` reads each selector cleanly.
- `test_staged_docs_symlinks_are_ignored_and_refused` *(pins Review Focus #3)*: symlinked `<run_dir>/docs/context.md` and symlinked `<run_dir>/docs` dir produce `None` in `artifacts` and raise `RunnerError` in `read_artifact`.
- `test_caller_is_run_tab_true_only_in_same_session` *(pins Review Focus #5)*: `build_report_index(..., caller_tab="w1:t2", same_session=True)` returns `caller_is_run_tab: True` when `"w1:t2"` is an agent or orchestrator tab, `False` when `caller_tab="w1:t1"`, and `False` when `same_session=False` even if `caller_tab="w1:t2"`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_prompts tests.unit.test_report -v`
Expected: FAIL on the new assertions

- [ ] **Step 3: Implement `prompts/delegate.md`, `herdr_review/report.py`, and `herdr_review/cli.py` changes**

- `prompts/delegate.md` Section 5: insert step 3 before `run finish` telling the agent to write `{RUN_DIR}/report.md` in Russian (Выполнено, Коммиты, Проверки, Решения и замечания, Незакоммиченные файлы) and adding the explicit fallback rule ("If writing `{RUN_DIR}/report.md` fails or is blocked by harness permissions, do NOT stop — still run `{RUNNER} run finish --run \"{RUN_DIR}\"` and print the complete summary in this tab").
- `herdr_review/report.py`:
  - Add `"handoff": "handoff.md"` to `_SIMPLE_ARTIFACTS`.
  - Add `_STAGED_DOC_ROLES = ("design", "context", "instructions")` and `_find_staged_doc(run_root: Path, role: str) -> str | None` scanning `_list_regular_files(run_root, "docs")` for `name == role or name.startswith(f"{role}.")`.
  - Update `_plan_location(run_root, run_json) -> tuple[tuple[str, ...], str] | None`: check `("plan", filename)` first (existing review behavior), else `("docs", filename)` via `_find_staged_doc(run_root, "plan")`.
  - Add `_sanitize_docs(run_json)` returning `{role: {"original": entry.get("original"), "canonical": entry.get("canonical"), "staged": bool(entry.get("staged"))}}` for known roles when `isinstance(run_json.get("docs"), Mapping)`, else `None`.
  - Add `_caller_is_run_tab(status, caller_tab, same_session) -> bool` checking `orchestrator.tab` and every `agents[*].tab`.
  - Expose `tab_title`, `mode`, `skill`, `docs`, `caller_is_run_tab`, and `artifacts.{handoff, design, context, instructions}` in `build_report_index`; handle `handoff`, `plan`, `design`, `context`, `instructions` in `read_artifact` (updating the unknown-selector error message).
- `herdr_review/cli.py`:
  - Compute `same_session = matches_herdr_session(run_json, environ)` in `cmd_report` and pass `caller_tab=environ.get("HERDR_TAB_ID"), same_session=same_session` to `build_report_index`.
  - Update `--artifact` help text in `build_parser()`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.unit.test_prompts tests.unit.test_report tests.unit.test_cli -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add prompts/delegate.md herdr_review/report.py herdr_review/cli.py tests/unit/test_prompts.py tests/unit/test_report.py
git commit -m "feat(report): add delegate report.md prompt, staged doc artifacts, and caller_is_run_tab"
```

---

### Task 5: Universal `herdr-review report --kind any` lookup & ambiguity handling

**Files:**
- Modify: `herdr_review/report.py` (candidate summary & selection helper)
- Modify: `herdr_review/cli.py:122-135,263-310,560-588`
- Test: `tests/unit/test_cli.py`, `tests/unit/test_report.py`, `tests/bats/report.bats`

**Interfaces:**
- Consumes: Task 4 (`build_report_index`), `session.resolve_workspace`, `status._parse_iso`
- Produces:
  - `report --kind` choices = `(*RUN_KINDS, "any")` (`status` and `close` remain `tuple(RUN_KINDS)`)
  - `report.select_any_candidate(candidates: Sequence[tuple[Path, RunStatus, Mapping | None]]) -> tuple[Path | None, list[dict]]` returning `(selected_run_dir, [])` when unambiguous or `(None, sorted_candidate_summaries)` when ambiguous
  - `cli.resolve_any_report_run(arg: str | None, environ: Mapping[str, str], cwd: Path) -> tuple[Path | None, list[dict]]`
  - `report --kind any --json`: prints `{"ambiguous": true, "candidates": [...]}` with exit 0 when ambiguous; normal index JSON when unambiguous
  - `report --kind any` (non-JSON, or with `--artifact` / `--review`): prints both candidates to stderr and exits 1 when ambiguous

- [ ] **Step 1: Write failing tests in `tests/unit/test_cli.py`, `tests/unit/test_report.py`, and `tests/bats/report.bats`**

Add tests in `tests/unit/test_report.py` / `tests/unit/test_cli.py`:
- `test_report_kind_any_single_candidate_and_non_git_delegate`: resolves when only `review` exists, when only `delegate` exists (including non-git workspace), and raises `RunnerError("no review or delegate runs ...")` when neither exists.
- `test_report_kind_any_unclosed_beats_newer_closed_and_ignores_dangling_symlink` *(pins Review Focus #4)*:
  - `delegate` (`phase: "delegated"`, `closed_at: None`, `started_at: 10:00`) + `review` (`phase: "finished"`, `closed_at: 13:05`, `finished_at: 13:00`) → selects `delegate`.
  - Dangling `latest` symlink + valid `latest-delegate` → selects `delegate` without error.
- `test_report_kind_any_two_unclosed_returns_ambiguous_json_and_text_error`:
  - Both `closed_at: None` → `main(["report", "--kind", "any", "--json"])` exits 0 with `{"ambiguous": True, "candidates": [...]}` sorted newest-first containing `run_kind`, `run_id`, `run_dir`, `tab_title`, `phase`, `started_at`, `finished_at`, `closed_at`, `branch`, `commits_count`.
  - Without `--json` (or with `--artifact report` + `--json`) → exits 1 with both candidates listed on stderr.
- `test_report_kind_any_both_closed_picks_newest_by_activity_timestamp`: compares `finished_at or started_at`, tie-breaking by `started_at`, then `status.json` mtime.
- `test_report_kind_any_explicit_run_and_herdr_review_run_and_bare_report_unchanged`:
  - `--run <review_dir> --kind any` and `--run <delegate_dir> --kind any` succeed; `--run <design_review_dir> --kind any` exits 1.
  - `HERDR_REVIEW_RUN` pointing to a `review` or `delegate` run is honored when no explicit arg is given.
  - Bare `herdr-review report` (no `--kind`) still resolves `review` (`latest`) only, even when a newer `delegate` exists.

Add bats test in `tests/bats/report.bats`:
- `@test "report --kind any: resolves single, detects ambiguity, preserves bare review default"`

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_report tests.unit.test_cli -v`
Expected: FAIL (`--kind any` rejected by argparse / missing helpers)

- [ ] **Step 3: Implement `select_any_candidate` in `herdr_review/report.py` and `--kind any` in `herdr_review/cli.py`**

- In `herdr_review/report.py`:
  - Implement `candidate_summary(run_dir: Path, status: RunStatus, run_json: Mapping | None) -> dict` producing the exact fields from Spec §6.2.
  - Implement `_activity_sort_key(run_dir: Path, status: RunStatus) -> tuple[float, float, float]` parsing `finished_at or started_at`, then `started_at`, then `status.json` mtime.
  - Implement `select_any_candidate(candidates)` following Spec §6.2: 1 unclosed (`closed_at is None`) → pick it; 2 unclosed → `(None, sorted newest-first)`; 0 unclosed → pick max `_activity_sort_key`.
  - Implement `format_ambiguous_error(candidates: Sequence[dict]) -> str` listing each candidate (`run_kind`, `run_id`, `tab_title`, `phase`, `run_dir`) and instructing `--kind review`, `--kind delegate`, or `--run <dir>`.
- In `herdr_review/cli.py`:
  - Change `report` parser's `--kind` choices to `(*RUN_KINDS, "any")`.
  - Implement `resolve_any_report_run(arg, environ, cwd)`:
    1. Explicit `arg` (not `"latest"`): validate `_run_kind_of(path)` is in `("review", "delegate")` (else raise `RunnerError(f"{path} is a {actual} run, not review or delegate")`), return `(path, [])`.
    2. No `arg` and `HERDR_REVIEW_RUN` set whose `_env_run_kind` is in `("review", "delegate")`: return `(env_dir, [])`.
    3. Resolve workspace via `resolve_workspace(cwd, require_git=False, allow_unsafe_root=True, environ=environ)`.
    4. Probe `latest` (with legacy bare-basename fallback) and `latest-delegate`, loading valid `(run_dir, RunStatus, run_json)` tuples while ignoring missing/dangling/wrong-repo/unreadable entries.
    5. If 0 candidates → raise `RunnerError(f"no review or delegate runs for this workspace under {project_dir}")`; if 1 → return `(candidates[0][0], [])`; if 2 → return `select_any_candidate(candidates)`.
  - In `cmd_report`: when `args.kind == "any"`, call `resolve_any_report_run`; if `run_dir is None`:
    - if `args.json and args.artifact is None and args.review is None`: print `json.dumps({"ambiguous": True, "candidates": candidates}, ensure_ascii=False, indent=2)` and return `0`.
    - else raise `RunnerError(format_ambiguous_error(candidates))`.

- [ ] **Step 4: Run unit and bats tests**

Run: `python3 -m unittest tests.unit.test_report tests.unit.test_cli -v && bats tests/bats/report.bats`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add herdr_review/report.py herdr_review/cli.py tests/unit/test_report.py tests/unit/test_cli.py tests/bats/report.bats
git commit -m "feat(report): add --kind any universal lookup and ambiguity response"
```

---

### Task 6: Modular universal `/herdr-review:done` skill (`SKILL.md` + `references/review.md` + `references/delegate.md`)

**Files:**
- Modify: `skills/done/SKILL.md`
- Create: `skills/done/references/review.md`
- Create: `skills/done/references/delegate.md`
- Test: `tests/unit/test_plugin.py`

**Interfaces:**
- Consumes: Task 3 (`tab_title`, `tab_label`, `cmd_status` live overlay on `finished` delegates), Task 4 (`caller_is_run_tab`, `docs`, `artifacts.{handoff, plan, design, context, instructions}`, `report.md`), Task 5 (`report --kind any --json`, `ambiguous: true`)
- Produces:
  - `skills/done/SKILL.md` (`< 24_000` UTF-8 bytes) — universal dispatcher (Steps 1–4) + shared one-question-at-a-time walkthrough (Step 5) + shared confirm-and-apply (Step 6)
  - `skills/done/references/review.md` — code-review audit protocol
  - `skills/done/references/delegate.md` — delegation audit protocol

- [ ] **Step 1: Write failing contract tests in `tests/unit/test_plugin.py`**

Update `SkillAgyContractTest` in `tests/unit/test_plugin.py` *(pins Review Focus #5)*:
- Update `test_done_skill_contract` & `test_done_walkthrough_safety`:
  - Assert `skills/done/SKILL.md` body `< AGY_SKILL_MAX_BYTES` (`24_000`).
  - Assert `skills/done/references/review.md` and `skills/done/references/delegate.md` both exist and are non-empty.
  - Verify frontmatter description covers both code reviews and delegated plan executions while still distinguishing `herdr-review close` (via `review` / `delegate` skill) and `HERDR_ENV=1`.
  - Verify `SKILL.md` contains: `<runner> report --kind any --json`, `"ambiguous": true`, session-launched `run_dir` & Russian trigger phrase priority («ревью закончилось» / «делегирование закончилось»), `design-review` rejection note, `references/review.md` and `references/delegate.md` dispatch + read-failure stop guard (do NOT call `close`), Step 5 walkthrough & Step 6 apply rules (all existing safety assertions updated to Step 5 / Step 6 numbering, plus git-delegate `scope: null` → `commits` branch, non-git `is_git: false` branch, unborn-HEAD `rev-parse --verify HEAD` / `symbolic-ref --short HEAD` branch, and tightly-scoped `git -C "<repo>" restore --worktree --source=<commit>^ -- <path>` exception).
  - Verify `references/review.md` preserves every existing `review` safety assertion (phase gate, notification race, artifact selectors, `commits`/`worktree`/`null` git audit, `caller_is_run_tab`, `close --run "<run_dir>" --json`, 3-part Russian audit).
  - Add `test_done_delegate_reference_contract` asserting `references/delegate.md` enforces:
    - `starting` / `failed` / `aborted` refuse `close`
    - `delegated` calls `<runner> status --run "<run_dir>" --json`, prioritizes `gone` over `waiting_for_user`, asks explicit plain-text confirmation before `<runner> run finish --run "<run_dir>"`, and re-checks `report --json` if `run finish` fails in a race
    - `finished` checks `caller_is_run_tab` AND checks live `<runner> status --run "<run_dir>" --json` before `close` (refusing to close while `working`/`starting`/`prompt_stalled`/`blocked`/`blocked-start`/`unknown`)
    - staged docs read strictly via `--artifact plan` / `design` / `context` / `instructions` / `handoff` (never reading `<run_dir>/docs/...` directly)
    - `git -C "<repo>" diff <head>..HEAD -- <plan>` check for in-repo plan modifications
    - commit attribution cross-checked against `report.md` «Коммиты» with explicit caveat when `report.md` is missing
    - unborn-HEAD (`rev-parse --verify HEAD`, `symbolic-ref --short HEAD`) and `is_git: false` handling
    - live-`status` leftovers reported as warnings in Part 2 rather than commit/discard questions.
  - Extend bash-block hygiene loop to validate every ` ```bash ` block in `skills/done/SKILL.md`, `skills/done/references/review.md`, and `skills/done/references/delegate.md` (no `$(`, backticks, `$HR`, `"<runner>"`, `--force`, direct `herdr` calls, or non-`-C "<repo>"` git calls).

- [ ] **Step 2: Run `test_plugin.py` to verify new contract tests fail**

Run: `python3 -m unittest tests.unit.test_plugin -v`
Expected: FAIL (missing `references/review.md` & `references/delegate.md`, old `SKILL.md` assertions)

- [ ] **Step 3: Author `skills/done/SKILL.md`, `skills/done/references/review.md`, and `skills/done/references/delegate.md`**

Follow Spec §6.3 completely:
- `skills/done/SKILL.md`:
  - Step 1: Preconditions (`HERDR_ENV=1`, standalone `realpath`, `<skill_dir>`, `BypassSandbox: true`).
  - Step 2: Arguments (`review`, `delegate`, Russian kind triggers, `<run_dir>`, `no-close`/`keep-open`, extra focus).
  - Step 3: Resolve run metadata (priority: explicit `<run_dir>` → explicit kind/session run → session-launched unaccepted `run_dir` → `<runner> report --kind any --json`; handle `"ambiguous": true` & `run_kind == "design-review"`).
  - Step 4: Load `<skill_dir>/references/review.md` or `<skill_dir>/references/delegate.md` (stop without calling `close` if unreadable).
  - Step 5: Shared one-question-at-a-time walkthrough (preserving all safety rules from old Step 8, cross-referencing Step 5 / Step 6).
  - Step 6: Shared sum up, confirm, apply (preserving all safety rules from old Step 9, adding explicit git-delegate `scope: null` → `commits` rule, `is_git: false`, unborn `HEAD` check, and the single scoped `git -C "<repo>" restore --worktree --source=<commit>^ -- <path>` exception for committed deletions when absent from disk & live `git status`).
- `skills/done/references/review.md`: complete code-review protocol (Steps R1–R4: Phase Gate, Artifact & Git Audit, Close with `caller_is_run_tab` guard, 3-Part Audit Report + Open Question criteria → hand off to `SKILL.md` Steps 5–6).
- `skills/done/references/delegate.md`: complete delegation protocol (Steps D1–D4: Phase Gate incl. `delegated` live check/`gone` precedence/`run finish` confirmation & race re-check, Report/Plan/Git/Non-git Audit incl. in-repo plan diff & `report.md` commit attribution, Close with `caller_is_run_tab` & `finished` live-status guards, 3-Part Audit Report + Open Question criteria → hand off to `SKILL.md` Steps 5–6).

- [ ] **Step 4: Run `test_plugin.py` (including `agy plugin validate --strict`) and check byte size**

Run: `wc -c skills/done/SKILL.md && python3 -m unittest tests.unit.test_plugin -v`
Expected: `skills/done/SKILL.md` < `24000` bytes; ALL tests in `test_plugin.py` (including `test_agy_plugin_validate_strict_passes`) PASS.

- [ ] **Step 5: Commit**

```bash
git add skills/done/SKILL.md skills/done/references/review.md skills/done/references/delegate.md tests/unit/test_plugin.py
git commit -m "feat(done): make /herdr-review:done universal and modular for review and delegate"
```

---

### Task 7: Launching skills (`--title` & `/done` cross-link), `README.md`, and `tests/SMOKE.md`

**Files:**
- Modify: `skills/delegate/SKILL.md`
- Modify: `skills/review/SKILL.md`
- Modify: `skills/design-review/SKILL.md`
- Modify: `README.md`
- Modify: `tests/SMOKE.md`
- Test: `tests/unit/test_plugin.py`

**Interfaces:**
- Consumes: Task 3 (`--title` CLI flag, tab formats), Task 6 (universal `/herdr-review:done`)
- Produces: Updated launching skills, docs, multi-host upgrade warning, and smoke checklist items

- [ ] **Step 1: Write failing contract tests in `tests/unit/test_plugin.py`**

Add/extend assertions in `SkillAgyContractTest` and `DocsAgyContractTest`:
- `test_delegate_skill_contract`: assert `--title`, `dl: <тема>` (or semantic tab description, not `dl-<run_id>: <profile>`), and `/herdr-review:done` cross-link in `## 7. Later` while preserving `<runner> close --kind delegate`.
- `test_review_skill_supports_agy_host` / `test_review_skill_cross_links_done_and_preserves_close`: assert `--title` and semantic tab description (`rv <тема>: orch`).
- `test_design_review_skill_contract`: assert `--title` and single-vs-multi model tab description (`dr: <тема>` / `dr <тема>: <профиль>`).
- `test_readme_and_smoke_cover_done_and_report`: assert `README.md` covers `--title`, semantic tab naming + single-vs-multi model rule, collision disambiguation, `terminal_id`, `report --kind any`, delegate `report.md`, universal `/herdr-review:done` for both `review` and `delegate`, and the multi-host upgrade warning; assert `tests/SMOKE.md` covers semantic tab naming and `/herdr-review:done` for delegation.

- [ ] **Step 2: Run `test_plugin.py` to verify new assertions fail**

Run: `python3 -m unittest tests.unit.test_plugin -v`
Expected: FAIL on the new launching-skill and docs assertions

- [ ] **Step 3: Update launching skills, `README.md`, and `tests/SMOKE.md`**

- `skills/delegate/SKILL.md`:
  - Update intro tab description (`dl: <тема>`).
  - Recognise optional `title=<text>` in `## 3. Arguments`; derive a concise 1–3 word plain semantic title (free of quotes, backticks, `$`, `:`, shell metacharacters) and pass `--title "<title>"` in `## 6. Launch`.
  - In `## 6. Launch` and `## 7. Later`, point to `/herdr-review:done` for auditing & closing finished delegations while preserving `<runner> close --kind delegate` for plain tab closing.
- `skills/review/SKILL.md`:
  - Recognise optional `title=<text>` in `## 3. Arguments`; derive short plain semantic title and pass `--title "<title>"` in `## 6. Launch`.
  - Update `## 7. Later` orchestrator tab description to `rv <тема>: orch`.
- `skills/design-review/SKILL.md`:
  - Update intro tab description (`dr: <тема>` for 1 reviewer, `dr <тема>: <профиль>` for 2+ reviewers).
  - Recognise optional `title=<text>` in `## 3. Arguments`; derive short plain semantic title and pass `--title "<title>"` in `## 6. Two-step launch and supervision`.
- `README.md`:
  - Update `review`, `done`, `design-review`, `delegate`, `The CLI`, and `During the run` sections with `--title`, semantic tab formats + single-vs-multi model rule + collision disambiguation + `terminal_id` ownership verification, delegate `report.md`, `report --kind any`, and universal `/herdr-review:done`.
  - Add an explicit upgrade note warning users with the plugin installed in multiple hosts (Claude Code, `agy`, Grok, Codex, OpenCode) to update all hosts together so an older `close` does not misclassify new tab labels as foreign and record `closed_at`. (Leave `CHANGELOG.md` and version bump untouched until the release commit, which will repeat this upgrade note.)
- `tests/SMOKE.md`:
  - Add smoke checklist coverage for semantic tab naming (including collision & single/multi `design-review`) and universal `/herdr-review:done` on a finished delegation (including `report.md`, resumed-tab guard, and `delegated`-idle confirmation).

- [ ] **Step 4: Run full verification suite (`tests/run.sh`)**

Run: `tests/run.sh`
Expected: PASS (100% of unit tests, `agy plugin validate --strict`, and bats tests green)

- [ ] **Step 5: Commit**

```bash
git add skills/delegate/SKILL.md skills/review/SKILL.md skills/design-review/SKILL.md README.md tests/SMOKE.md tests/unit/test_plugin.py
git commit -m "feat(skills,docs): add --title passing, universal /done cross-links, and docs"
```
