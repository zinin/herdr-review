# Semantic Tab Naming & Universal `/herdr-review:done` — Design

Date: 2026-12-15
Branch: `feat/tab-names-and-universal-done`

## 1. Intent and Why

When running multiple reviews, delegations, or tasks concurrently in `herdr`, current tab labels like `dl-dlg4td: agy-neon` and `rv-hr4a1b: codex` carry random run IDs instead of what work is happening, making it hard to tell which tab belongs to which task. At the same time, after delegating a plan with `/herdr-review:delegate`, the user can either continue directly in the delegated tab or return to the originating session — and when returning to the originating session, there is currently no `/done`-style workflow to audit the delegated agent's work against the session context, close its tab safely, and ask about anything that looks wrong.

This design solves both problems together:

1. **Semantic, concise tab names** across `/delegate`, `/review`, and `/design-review` (plus matching desktop notifications), showing the task topic and showing the model/profile name only where multiple models run simultaneously.
2. **Universal `/herdr-review:done`** supporting both `review` and `delegate` runs, backed by structured delegate reporting (`report.md`, initial `uncommitted` snapshot, and `report --kind any` auto-resolution).

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- Immediately recognizable, short tab names in `herdr` without random `run_id` noise.
- Show model/profile name in tab labels **only when more than one model runs simultaneously** (code review reviewers, and multi-reviewer design reviews); omit it for single-model runs (`delegate`, single-reviewer `design-review`) and for fixed-role `orch`/`fixer` tabs.
- Single `/herdr-review:done` entry point that accepts both finished `review` and `delegate` runs from the originating session: audits artifacts + actual git/workspace state against session context, closes finished tab(s) safely, walks through open questions one at a time, and applies/commits confirmed fixes.
- Full backwards compatibility for pre-existing runs on disk (legacy `run.json`/`status.json` without `tab_title`/`tab_label`/`uncommitted`/`report.md`) and for existing bare CLI defaults (`herdr-review report`, `status`, `close` without `--kind` remain `review`-only).

### Non-Goals
- Do **not** add `design-review` to `/herdr-review:done` — `design-review` runs inline in the calling session and finishes itself.
- Do **not** auto-close delegated tabs on `run finish` (`spec.auto_close_allowed` stays `False`); closing happens only via explicit `herdr-review close` or `/herdr-review:done`.
- Do **not** change `agent` internal names (`<run_id>-<profile>`, `<run_id>-orch`, `<run_id>-fixer`), run directory naming (`<timestamp>-<run_id>`), or `herdr agent focus <name>` mechanics — `run_id` remains the unique internal identifier everywhere under the hood.

### Anti-Goals
- **Breaking Antigravity's 24 KB skill size limit** (`AGY_SKILL_MAX_BYTES = 24_000` enforced by `tests/unit/test_plugin.py` and `agy plugin validate --strict`). `skills/done/SKILL.md` is currently 23,311 bytes, so bloating it inline would fail validation.
- **Weakening safety invariants:**
  - Never closing a foreign or user-renamed tab in `herdr` after a server restart or manual rename.
  - Never closing an in-progress, `failed`, or `aborted` run in `/done`, and never passing `--force`.
  - Never editing files, running `run finish`, reverting commits, or committing before explicit user confirmation.
  - Never silently guessing when both a `review` and a `delegate` run are open and ambiguous.

## 3. Constraints

- **Skill size budget:** Every `skills/<name>/SKILL.md` body must stay strictly under 24,000 UTF-8 bytes and pass `agy plugin validate --strict`.
- **Multi-host Agent Skills compatibility:** Skills must keep working across Claude Code, Antigravity CLI (`agy`), Grok, Codex (`~/.agents/skills/<symlink>`), and OpenCode, obeying `BypassSandbox: true` and shell-prefix hygiene (no `$(...)`, backticks, quotes around `<runner>`, or redirections in bash blocks).
- **CLI backwards compatibility:** `herdr-review report`, `status`, and `close` without `--kind` must keep resolving `latest` (code review only), and `close` must continue refusing implicit delegate closes unless `--kind delegate` or an explicit `<run_dir>` is passed.
- **No direct `herdr` screen scraping in `/done`:** `/done` continues to read run state and artifacts exclusively through `<runner> report` / `<runner> status` / `<runner> close` and read-only `git -C "<repo>"` commands — never calling `herdr agent read` or reading `~/.local/state/herdr-review/runs/...` directly.
- **Non-git workspace support:** `delegate`, `design-review`, `status`, `report --kind any`, `close`, and `/done` (for delegate) must all work cleanly in non-git workspaces.

## 4. Approaches Considered

### Shared CLI Foundation (common to all approaches)
- **Tab title generation:** Add an optional `--title` flag to `launch`, `delegate`, and `design-review` so launching skills pass a concise semantic topic (1–3 words), with an automatic deterministic fallback in the CLI derived from plan/design filename, git branch name, description, or workspace basename when `--title` is omitted. A CLI-only heuristic without `--title` was rejected because branches like `master` or `feat/TASK-42` carry no semantic meaning.
- **Tab ownership protection (`_check_tab`):** Store the exact base `tab_label` on each agent/orchestrator record in `status.json` (and `tab_title` in `run.json`). `_check_tab` verifies that the live tab label equals `base` or `base + suffix` for one of the known status suffixes, falling back to legacy `<tab_prefix>-<run_id>:` for older runs.
- **Universal run discovery:** Keep bare `report` review-only and add `--kind any` on `report` to resolve across `review` and `delegate` in a single CLI call (or return structured `ambiguous: true` with both candidates).

### How to Structure Universal `/herdr-review:done`

1. **Approach 1 — Modular `skills/done/` (`SKILL.md` + `references/review.md` and `references/delegate.md`)** *(Chosen)*
   - `skills/done/SKILL.md` (~7–10 KB) holds preconditions, argument parsing, run resolution (`report --kind any --json` + ambiguity prompt), dispatch to the matching reference file inside `skills/done/references/`, and the shared one-question-at-a-time walkthrough + confirm-and-apply steps.
   - `skills/done/references/review.md` and `skills/done/references/delegate.md` hold the kind-specific phase gates, artifact fetching, git/workspace audit, closing, and 3-part Russian summary instructions.
   - *Trade-offs:* Keeps `SKILL.md` far under 24 KB, uses standard Agent Skills progressive disclosure (works via directory symlinks in Codex/OpenCode and native packaging in Claude Code/Grok/`agy`), avoids loading the unused protocol into context, and keeps all `/done` documentation together in `skills/done/`. Costs one local file read of the selected reference file after `report --kind any --json`.

2. **Approach 2 — CLI-served audit guides (`prompts/done-*.md` via `<runner> report --guide`)**
   - Same CLI foundation, but `review` and `delegate` audit guides live in `prompts/` and are served by `<runner>` (similar to `design-review`'s `run caller`).
   - *Trade-offs:* Eliminates reading files outside the repo under extreme sandboxes and allows template interpolation, but splits one skill's instructions across `skills/done/` and `prompts/`, adds a new CLI surface for static instructions, and complicates maintenance and contract testing.

3. **Approach 3 — Inline everything into `skills/done/SKILL.md`** *(Rejected)*
   - *Trade-offs:* Single file, no secondary read, but `SKILL.md` is already at 23.3 KB of 24 KB; fitting delegate support would require stripping battle-tested safety rules covered by `test_plugin.py` and leave zero headroom.

**Decision:** User selected **Approach 1**.

## 5. Detailed Design — Part 1: Semantic Tab Naming & Notifications

### 5.1 Tab Label Format *(User-decided)*

Base labels (before status suffix) for new runs with `tab_title`:

| Run kind | Condition / Role | Base label | Examples with suffixes |
|---|---|---|---|
| `delegate` | Worker (always 1 model) | `dl: <title>` | `dl: tab-names`, `dl: tab-names ❓`, `dl: tab-names ✓`, `dl: tab-names ✗` |
| `review` | Orchestrator | `rv <title>: orch` | `rv tab-names: orch`, `rv tab-names: orch ❓`, `rv tab-names: orch ✓` |
| `review` | Code reviewer | `rv <title>: <profile>` | `rv tab-names: codex ⏳`, `rv tab-names: grok ✓`, `rv tab-names: claude-opus ❓` |
| `review` | Fixer | `rv <title>: fixer` | `rv tab-names: fixer ⏳`, `rv tab-names: fixer ✓` |
| `design-review` | Single usable reviewer (`len == 1`) | `dr: <title>` | `dr: tab-names ⏳`, `dr: tab-names ✓`, `dr: tab-names ❓`, `dr: tab-names ✗` |
| `design-review` | Multiple usable reviewers (`len > 1`) | `dr <title>: <profile>` | `dr tab-names: codex ⏳`, `dr tab-names: grok ✓` |

Notes:
- **Code review with 1 reviewer** *(our call)*: still uses `rv <title>: <profile>` rather than `rv: <title>`, because a code review always opens `orch` (and potentially `fixer`) alongside the reviewer tab, so the reviewer tab needs a role/identifier after `:` anyway and `<profile>` is shorter and more informative than `reviewer`.
- **Grid layout (`review`, `layout == "grid"`):** Orchestrator tab uses `rv <title>: orch`; reviewer and fixer panes use the same `_label()` format (`rv <title>: <profile>`, `rv <title>: fixer`) via `pane_rename`.
- **Status suffixes** remain unchanged:
  - `KNOWN_TAB_SUFFIXES = ("", " ⏳", " ✓", " ✗", " ❓")`.
  - `delegate` has no ` ⏳` while working (matches current behavior: plain base label while working, ` ❓` on `notify --sound request`, ` ✓` on `finish`, ` ✗` on `fail`).

### 5.2 Title Input, Sanitization, and Fallback Derivation *(Our call)*

Add `--title <text>` (optional) to CLI commands `launch`, `delegate`, and `design-review`, and a `title: str | None = None` field to `LaunchOptions`, `DelegateOptions`, and `DesignReviewOptions`.

Centralize title normalization and label formatting in `herdr_review/session.py`:

- **Length caps:**
  - `SINGLE_TAB_TITLE_MAX = 24` — used when the label has no `: <who>` segment (`delegate`, single-reviewer `design-review`).
  - `MULTI_TAB_TITLE_MAX = 18` — used when the label carries `: <who>` (`review`, multi-reviewer `design-review`).
  - For `design-review`, `usable` reviewers are already resolved during preflight before `tab_title` is computed, so `len(usable) == 1` vs `> 1` selects both the cap and the label shape cleanly.
- **`sanitize_tab_title(raw: str | None, *, max_len: int) -> str | None`:**
  1. Return `None` if `raw` is not a non-empty string.
  2. Replace ASCII control characters (`\x00-\x1f`, `\x7f`) and `:` with spaces (so `:` never confuses the `prefix <title>: <who>` visual separator).
  3. Strip status emojis (`⏳`, `✓`, `✗`, `❓`) and variation selectors (`\ufe0f`).
  4. Collapse consecutive whitespace to single spaces and `.strip()`.
  5. If longer than `max_len`, trim cleanly to `max_len` (preferring a word/hyphen boundary if it preserves at least 60% of `max_len`, stripping trailing spaces, hyphens, and punctuation).
  6. Return `None` if empty after cleaning.
- **`derive_tab_title(...) -> str`:**
  - First try `sanitize_tab_title(explicit_title, max_len=max_len)`.
  - If `None`, try fallback candidates in order per run kind, returning the first one that sanitizes to a non-empty string:
    - Filename stem helper `_stem_title(path)`: extract `Path(path).stem`, strip leading date prefix (`YYYY-MM-DD-` or `YYYYMMDD-`), strip trailing role suffixes (`-implementation-plan`, `-plan`, `-design`, `-spec`, `-draft`, `-notes`, case-insensitive), and reject generic stems (`plan`, `design`, `spec`, `draft`, `readme`, `notes`, `context`, `instructions`, `untitled`).
    - Branch helper `_branch_title(branch)`: reject `None` and generic branch names (`master`, `main`, `develop`, `dev`, `head`, case-insensitive); strip common leading prefixes (`feat/`, `feature/`, `fix/`, `bugfix/`, `hotfix/`, `chore/`, `refactor/`, `docs/`, `task/`, `wip/`, case-insensitive); take the remainder (replacing `/` with `-`).
    - **`delegate` fallback order:** plan filename stem → design filename stem → git branch → `basename_slug(workdir)` → `run_id`.
    - **`design-review` fallback order:** design filename stem → plan filename stem → draft filename stem → git branch → `basename_slug(workdir)` → `run_id`.
    - **`review` fallback order:** git branch → plan filename stem (only when `--plan` resolves to a file path, not free text) → first words of `--description` (excluding `(not provided)`) → `basename_slug(workdir)` → `run_id`.
- **Skill guidance (`skills/delegate/SKILL.md`, `skills/review/SKILL.md`, `skills/design-review/SKILL.md`):**
  - Recognise optional `title=<text>` in arguments (or user-specified tab name).
  - Otherwise derive a concise 1–3 word semantic title from the plan, design, description, or session context (short, plain text free of quotes, backticks, `$`, `:`, and shell metacharacters — e.g. `tab-names`, `auth-retry`, or short Russian phrase matching the session) and pass `--title "<title>"`.

### 5.3 Storage, Relabeling, and Tab Ownership Verification

- **Persistence:**
  - Save `"tab_title": tab_title` in `run.json` and `status.json` for all three run kinds.
  - Save `"tab_label": base_label` (without status suffix) on:
    - `status.data["orchestrator"]["tab_label"]` in `launch.py`
    - `status.data["agents"][name]["tab_label"]` in `delegate.py`, `pool.py:_place_tabs`, `pool.py:start_reviewers_pool` (grid panes too, for consistent `_label`), and `runner.py:start_fixer`.
- **Helper `format_tab_label(run_kind: str, tab_title: str | None, *, run_id: str, tab_prefix: str, role: str, profile: str | None = None, multi_model: bool = True) -> str`:**
  - When `tab_title` is non-empty:
    - `delegate` → `f"dl: {tab_title}"`
    - `design-review` with `not multi_model` → `f"dr: {tab_title}"`
    - `design-review` with `multi_model` → `f"dr {tab_title}: {profile}"`
    - `review` with `role == "orchestrator"` → `f"rv {tab_title}: orch"`
    - `review` with `role == "fixer"` → `f"rv {tab_title}: fixer"`
    - `review` with `role == "reviewer"` → `f"rv {tab_title}: {profile}"`
  - When `tab_title` is `None` (legacy runs):
    - `f"{tab_prefix}-{run_id}: {who}"` where `who` is `"orch"`, `"fixer"`, or `profile`.
- **Relabeling (`pool.py`, `delegate.py`):**
  - `_label(name, state)` reads `base = a.get("tab_label")` (falling back to `format_tab_label(...)` using `self.run.get("tab_title")` and `multi_model = len(self.run.get("reviewers") or []) > 1`) and returns `base + suffix`.
  - `_relabel_orch(suffix)` reads `base = o.get("tab_label")` (falling back to `format_tab_label("review", self.run.get("tab_title"), ..., role="orchestrator")`) and renames to `base + suffix`.
  - `DelegateWorkflow._relabel_worker(suffix)` reads `base = a.get("tab_label")` (falling back to `format_tab_label("delegate", self.run.get("tab_title"), ..., role="delegate", profile=a["profile"])`) and renames via `_rename_tab_if_ours`.
- **Tab ownership check (`pool.py:_check_tab`):**
  1. Look up expected `tab_label` for `tab` in `self.status.data`:
     - Check `orchestrator` if `orchestrator.get("tab") == tab`.
     - Else check `agents.values()` for an entry with `a.get("tab") == tab`.
  2. If a non-empty string `expected_base` is found:
     - Return `"ours"` iff `isinstance(label, str)` and `label in {expected_base + s for s in KNOWN_TAB_SUFFIXES}`.
  3. Else (legacy run without `tab_label`, or an unrecorded tab):
     - Fall back to `isinstance(label, str) and label.startswith(f"{self.spec.tab_prefix}-{self.run_id}:")`.
  4. Otherwise log and return `"foreign"` (tab stays open / unrenamed).

### 5.4 Notifications & CLI Summaries *(Our call)*

- **Notifications** use `tag = self.run.get("tab_title") or self.run_id`:
  - `delegate` finish: `"herdr-review: план выполнен"`, body `f"{tag} ({profile}): готово, коммитов {len(recorded)}"`
  - `delegate` fail: `"herdr-review: ошибка делегирования"`, body `f"{tag} ({profile}): {reason}"`
  - `review` finish: `"herdr-review: готово"`, body `f"{tag}: отзывов {reviews}, коммитов {len(data['commits'])}"`
  - `design-review` finish: `"herdr-review: дизайн-ревью готово"`, body `f"{tag}: отзывов {reviews_count}"`
- **CLI outputs:**
  - `launch`, `delegate`, and `design-review` include `"tab_title"` (and `"tab_label"` for `launch` and `delegate`) in their JSON return dicts.
  - Text summaries of `cmd_launch` and `cmd_delegate` show the tab label beside the tab ID (e.g. `вкладка w1:t2 «dl: tab-names»`); `cmd_status` includes `title: <tab_title>` when present.

## 6. Detailed Design — Part 2: Delegate Reporting & Universal `/herdr-review:done`

### 6.1 Delegate Run Artifacts & Reporting

1. **Initial `uncommitted` snapshot (`herdr_review/delegate.py`):**
   - In `launch_delegate`, when `is_git` is `True`, capture `uncommitted = gitutil.status_lines(workdir)` (works on unborn branches too) and store `"uncommitted": uncommitted` in `run.json` (and `None` when `not is_git`).
   - `report.py:_uncommitted_paths()` already parses `run.json["uncommitted"]`, so `uncommitted_paths` works out of the box for new delegate runs (and returns `[]` for legacy ones).

2. **Structured completion report (`prompts/delegate.md`):**
   - Update section 5 ("Completion Boundary") so that **before** calling `{RUNNER} run finish --run "{RUN_DIR}"`, the delegated agent writes a concise Russian summary to `{RUN_DIR}/report.md` containing:
     - **Выполнено:** задачи плана (что сделано, что пропущено или изменено относительно плана и почему).
     - **Коммиты:** список созданных коммитов (хэш и тема).
     - **Проверки:** какие сборки/тесты/линтеры запускались и их результат.
     - **Решения и замечания:** принятые по ходу решения, исправленные и отложенные Minor-замечания (с причинами).
     - **Незакоммиченные файлы:** что оставлено незакоммиченным (если есть).
   - Then run `{RUNNER} run finish --run "{RUN_DIR}"`, then print the summary in the tab and wait for the user.
   - Note: writing `{RUN_DIR}/report.md` *before* `run finish` eliminates the post-notification race for delegate runs. Every supported harness (`claude`, `codex`, `opencode`, `agy`) already grants write access to `{RUN_DIR}`.

3. **`herdr_review/report.py` extensions:**
   - Extend `build_report_index(run_dir, status, run_json)` to include:
     - `tab_title`: `rj.get("tab_title")` (or `out.get("tab_title")`)
     - `mode`: `out.get("mode") or rj.get("mode")`
     - `skill`: `out.get("skill") or rj.get("skill")`
     - `docs`: when `isinstance(rj.get("docs"), Mapping)`, expose a sanitized dict mapping each role (`plan`, `design`, `draft`, `context`, `instructions`) to `{"original": ..., "canonical": ..., "staged": bool(...)}` (never leaking raw `run.json` internals like env/args).
   - Extend artifact discovery & `read_artifact` *(our call — preserves the no-direct-reads constraint for lost-context recovery)*:
     - Add `"handoff": "handoff.md"` to `_SIMPLE_ARTIFACTS` (exposed as `artifacts["handoff"]` in the index when present, fetched via `--artifact handoff`).
     - Support staged delegate/design-review documents inside `<run_dir>/docs/` via `_find_staged_doc(run_root, role)` matching `<role>.*` (or exact `<role>`) among regular non-symlink files in `<run_dir>/docs/`:
       - `plan`: check `<run_dir>/plan/` first (existing `review` behavior); if absent, fall back to `<run_dir>/docs/plan.*`.
       - `design`, `context`, `instructions`: exposed as `artifacts["design"]`, `artifacts["context"]`, `artifacts["instructions"]` (index entry or `None`) when staged under `<run_dir>/docs/`, and readable via `--artifact design`, `--artifact context`, `--artifact instructions`.
     - Note: in-repo plan/design files are not staged (so `artifacts.<role>` is `None` and `/done` reads them directly inside `<repo>` using `docs.<role>.canonical` / `docs.<role>.original`); staged copies (external plan/design, `context`, and `instructions` including inline `--instructions` where `original` is `None`) are always read strictly through `<runner> report --run "<run_dir>" --artifact <role>`.

### 6.2 Universal Run Lookup: `herdr-review report --kind any`

- **CLI flag:** Extend `report --kind` choices to `(*RUN_KINDS, "any")` (keep `status` and `close` `--kind` choices unchanged as `tuple(RUN_KINDS)`).
- **Backwards compatibility:** Bare `herdr-review report` (without `--kind` and without explicit `--run`) continues to resolve `review` (`latest`) only.
- **Explicit `--run <dir>` with `--kind any`:** Accepted when `<dir>` is a `review` or `delegate` run; rejected with `RunnerError` if `<dir>` is a `design-review` run (or another unsupported kind).
- **Resolution of `report --kind any` without an explicit `<run_dir>` (or with `latest`):**
  1. If `HERDR_REVIEW_RUN` is set (and no positional/flag `arg`) and its `run_kind` is `"review"` or `"delegate"`, return that run directory directly.
  2. Resolve workspace via `resolve_workspace(cwd, require_git=False, allow_unsafe_root=True, environ=environ)`.
  3. Look up both `review` (`latest`, including legacy bare-basename fallback) and `delegate` (`latest-delegate`) under `<runs_dir>/<project_slug>/`. Ignore any symlink whose target doesn't exist, belongs to another repo, or has unreadable `status.json`.
  4. Apply deterministic selection rules over the 0, 1, or 2 found candidates:
     - **0 candidates:** raise `RunnerError(f"no review or delegate runs for this workspace under {project_dir}")`.
     - **1 candidate:** select it and return the normal report output.
     - **2 candidates (`review` and `delegate`):**
       - Define each candidate's activity timestamp as `parse_iso(finished_at or started_at)` (falling back to `started_at`, then `status.json` mtime; tie-breaking by `started_at`, then `mtime`).
       - Let `is_open_finished(c) = (c.phase == "finished" and c.closed_at is None)` and `is_unclosed(c) = (c.closed_at is None)`.
       - **Rule 1 (Ambiguous):** If BOTH have `is_open_finished`, OR one has `is_open_finished` while the other has `is_unclosed` AND a strictly newer activity timestamp → **ambiguous**.
       - **Rule 2 (Single finished unclosed):** Else if exactly one has `is_open_finished` → pick that one.
       - **Rule 3 (Fallback by recency):** Else pick the candidate with the newer activity timestamp.
  5. **Ambiguity response:**
     - With `--json` (and without `--artifact`/`--review`): exit `0` and print:
       ```json
       {
         "ambiguous": true,
         "candidates": [
           {
             "run_kind": "review",
             "run_id": "hr4a1b",
             "run_dir": "/abs/path/...",
             "tab_title": "tab-names",
             "phase": "finished",
             "started_at": "...",
             "finished_at": "...",
             "closed_at": null,
             "branch": "feat/...",
             "commits_count": 2
           },
           {
             "run_kind": "delegate",
             "run_id": "dlg4td",
             "run_dir": "/abs/path/...",
             "tab_title": "tab-names",
             "phase": "finished",
             "started_at": "...",
             "finished_at": "...",
             "closed_at": null,
             "branch": "feat/...",
             "commits_count": 5
           }
         ]
       }
       ```
       sorted newest-first.
     - Without `--json` (or when `--artifact`/`--review` is passed on an ambiguous `--kind any`): exit `1` with a clear stderr message listing both candidates (`run_kind`, `run_id`, `tab_title`, `phase`, `run_dir`) and instructing the caller to pass `--kind review`, `--kind delegate`, or `--run <dir>`.

### 6.3 Modular `/herdr-review:done` Skill (`skills/done/`)

Directory layout:
```
skills/done/
├── SKILL.md                  # Dispatcher + shared walkthrough (step 5) + confirm/apply (step 6); target ~8–10 KB (< 24 KB limit)
└── references/
    ├── review.md             # Code-review phase gate, artifact & git audit, close, 3-part Russian report
    └── delegate.md           # Delegate phase gate (incl. live check on delegated), report & git/plan audit, close, 3-part Russian report
```

#### `skills/done/SKILL.md` (Dispatcher + Shared Steps)
- **Frontmatter:** `name: done`; `description` covers both code reviews and delegated plan executions («ревью закончилось», «делегирование закончилось», «проверь итоги и закрой вкладки»), explicitly distinguishing plain tab closing without auditing (`herdr-review close` via `review` or `delegate` skill) and keeping `HERDR_ENV=1`.
- **Step 1 — Preconditions:** `HERDR_ENV=1`, resolve `<runner>` via standalone `realpath "<skill_dir>/../../bin/herdr-review"` (fallback `command -v herdr-review`), `BypassSandbox: true` rules, and note `<skill_dir>` (the real directory of `SKILL.md`) for reading `references/review.md` or `references/delegate.md`.
- **Step 2 — Arguments** (any order):
  - `review` or `delegate` → explicit `--kind`.
  - Explicit run directory path → `--run "<dir>"`.
  - `no-close`, `keep-open`, or «не закрывай вкладки» → skip `close`.
  - Remaining free text → extra audit focus or question.
- **Step 3 — Fetch run metadata and resolve kind:**
  - Explicit `<run_dir>`: `<runner> report --run "<dir>" --json` (adding `--kind review` or `--kind delegate` if also given).
  - Explicit kind without `<run_dir>`: `<runner> report --kind <kind> --json`.
  - Neither: `<runner> report --kind any --json`.
  - Exit 1 → print stderr verbatim and stop.
  - If JSON has `"ambiguous": true` → show the candidates concisely in Russian (`review` / `delegate`, `tab_title` or `run_id`, `phase`, время, число коммитов) and ask the user which one to audit (host question tool or plain text). After they pick, call `<runner> report --run "<chosen_run_dir>" --json`.
  - If `run_kind == "design-review"` → explain in Russian that `/done` audits `review` and `delegate` runs (design-review runs directly in the calling session), print `<runner> close --run "<run_dir>"` for plain closing, and stop.
  - Lock onto the exact resolved `run_dir` for every subsequent `<runner>` command — never `latest`.
- **Step 4 — Load the kind-specific audit protocol:**
  - `run_kind == "review"` → read `<skill_dir>/references/review.md` and execute its Phase Gate, Artifact/Git Audit, Close, and 3-Part Report steps.
  - `run_kind == "delegate"` → read `<skill_dir>/references/delegate.md` and execute its Phase Gate, Artifact/Git Audit, Close, and 3-Part Report steps.
- **Step 5 (Shared) — Walk through open questions one at a time:**
  - Identical protocol to existing step 8 of `skills/done/SKILL.md` (plain text, 1 question per message, `Вопрос <i>/<N>: <название>` with optional `(замечание #<n>)` for review `issues.md` items, `О чём речь:`, ≥ 2 variants with `Плюсы:`/`Минусы:`, single `Рекомендую <X>, потому что`, `Уже решено:`, «да»/«ок», «стоп», «остальное по рекомендациям» / «дальше сам» / «решай сам» without invoking `/herdr-review:auto-decide`).
- **Step 6 (Shared) — Sum up, confirm, apply:**
  - Identical safety protocol to existing step 9 of `skills/done/SKILL.md` (read-only until user confirms summary; «Изменю:» / «Оставляю как есть:» / «Не решено:»; `git -C "<repo>"` branch & status checks; `uncommitted_paths` + live `status` protection; whole-decision commit rule; no destructive git commands; checks and commit through `<runner> exclusive -- ...`; `BypassSandbox: true` for `git add`; never push).
  - Non-git delegate refinement (`is_git: false`) *(our call)*: skip git status/branch/commit steps, ask «Внести эти правки?», apply edits under `<repo>`, run project checks via `<runner> exclusive -- ...`, report edits and check results.
  - Unborn-HEAD git delegate refinement (`is_git: true`, `head: null`) *(our call)*: check whether `HEAD` exists yet via `git -C "<repo>" rev-parse --verify HEAD`.
    - If `HEAD` is **still unborn** (no commits exist in the repo yet): verify current unborn branch via `git -C "<repo>" symbolic-ref --short HEAD` matches `branch` (when `branch` is non-null), ask «Внести эти правки без коммита?» (never creating the repository's initial root commit), apply edits safely respecting live `git status`, run checks via `<runner> exclusive -- ...`, and leave changes uncommitted.
    - If commits **now exist** (`HEAD` is valid): verify `git -C "<repo>" rev-parse --abbrev-ref HEAD` matches `branch` (when `branch` is non-null; if `branch` is `None` or `"HEAD"`, skip ancestry since `head` is null and warn if detached) and apply normal safe commit rules.
  - Live-`status` protection invariant for `delegate` *(our call)*: Step 6 keeps the **exact same** live-`status` protection as `review` — every path listed by live `git status` and every path in `uncommitted_paths` is treated as potentially holding the user's work (never committed, deleted, moved, rewritten wholesale, or reverted with destructive git commands). Consequently, Step 5 only offers variants Step 6 can safely carry out (e.g., editing specific defective lines in place leaving the file uncommitted, or restoring a **committed** accidental deletion of `docs/superpowers/` via `git -C "<repo>" show <head>:<path>` + writing the file + safe `add`/`commit`). Uncommitted leftovers or uncommitted deletions in live `git status` are reported as warnings in Part 2 rather than commit/discard questions.
  - **Hard rule:** never edit files, revert commits, or commit before the user confirms the summary.

#### `skills/done/references/review.md`
- Carries over the complete, verbatim safety rules of existing steps 4–7 of `skills/done/SKILL.md`:
  - Review phase gate (`starting`/`reviewing`/`aggregating`/`fixing`/`disputed` → do NOT close, point to orchestrator tab using `orchestrator.tab_label` or fallback `rv-<run_id>: orch`; `aborted` → do NOT close, print `close --run`; only `finished` proceeds; notification race re-check).
  - Artifact fetching via `<runner> report --run "<run_dir>"` (`report`, `issues`, `decisions`, `fix-reports`, `fix-tasks`, `plan`, selective `--review`).
  - Read-only git verification (`commits`, `worktree`, legacy `scope: null`, fixer commit attribution, `uncommitted_paths`, post-run commits).
  - Safe tab closing (`<runner> close --run "<run_dir>" --json`, respecting `no-close`/`keep-open`/`closed_at`, never `--force`).
  - 3-part Russian audit report + criteria for open questions, handing off to `SKILL.md` steps 5–6.

#### `skills/done/references/delegate.md`
- **Phase gate (`delegate`):**
  - `phase == "starting"`: do NOT close; report `run_id`, `tab_title`, `phase`, stop.
  - `phase in ("failed", "aborted")`: do NOT close; show agent `reason` / `abort_reason` (and `report.md` if `artifacts.report` exists), tell the user the tab was left open for inspection, print `<runner> close --run "<run_dir>"`, stop.
  - `phase == "delegated"`: check live state via `<runner> status --run "<run_dir>" --json` (read-only; never call `herdr` directly).
    - If delegate agent live `state` is `working`, `starting`, `prompt_stalled`, `blocked`, `blocked-start`, or `unknown`, OR `waiting_for_user` is `true`: **do NOT close**; report `run_id`, `tab_title`, `phase`, live `state`, `background`/`reason`, and tab label (`tab_label` or fallback `dl-<run_id>: <profile>`), then stop.
    - If delegate agent live `state` is `idle`, `done`, or `gone` (agent finished without calling `run finish`, or user finished manually in that tab): **do NOT close yet and do NOT run `run finish` yet**. If `is_git` and `head` is non-null, optionally read `git -C "<repo>" log --oneline --first-parent --no-color --no-show-signature <head>..HEAD` (read-only) to show how many commits landed. Ask the user in plain Russian text and end your turn: explain that `run finish` was not called while the agent is `<state>`, and ask whether to mark the delegation finished (`run finish`), audit the result, and close the tab (or leave open if `keep-open` was requested). Only on explicit yes → call `<runner> run finish --run "<run_dir>"`, re-fetch `<runner> report --run "<run_dir>" --json`, and proceed to the audit below. On no → stop without changes.
  - `phase == "finished"` → proceed to audit.
  - Any other unexpected `phase` → do NOT close; report `run_id` and `phase`, stop.
- **Fetch artifacts and inspect workspace / git state (read-only):**
  - Read `report.md` via `<runner> report --run "<run_dir>"` if `artifacts.report` is present. If absent, explicitly note in the audit that `report.md` is missing (legacy or manual finish) and audit from git/workspace + plan.
  - Read the plan (and design/context/instructions if needed) to verify every task was covered:
    - If inside `<repo>` (`docs.plan.canonical` without staged copy, or `docs.design.original` inside `<repo>`), read it from `<repo>`.
    - If external / staged (`artifacts.plan`, `artifacts.design`, `artifacts.context`, `artifacts.instructions` present), read strictly via `<runner> report --run "<run_dir>" --artifact <role>` — never read `<run_dir>/docs/...` paths directly.
    - If prior session context was lost (`/clear` or compaction), fetch `artifacts.handoff` (`--artifact handoff`) plus any present staged `design`, `context`, `instructions`, and `plan` artifacts via `<runner> report`.
  - When `is_git` is `true` (always passing `-C "<repo>"`, strictly read-only until confirmation):
    - Check whether `HEAD` exists (`git -C "<repo>" rev-parse --verify HEAD`):
      - When `HEAD` exists: check `git -C "<repo>" rev-parse --abbrev-ref HEAD` against `branch` (flag unexpected branch switch). When `head` is non-null, check `git -C "<repo>" merge-base --is-ancestor <head> HEAD` (flag branch rewrite). Inspect commits in `commits` (`git -C "<repo>" -c core.quotePath=false show --no-color --no-show-signature --name-status <hash>`, and inspect commit diffs relevant to plan tasks and session decisions). When `branch` and ancestry hold (or `head` is null and `branch` holds), check `git -C "<repo>" log --oneline --first-parent --no-color --no-show-signature <head>..HEAD` (or `HEAD` when `head` is null) and separate any commits not in `commits` as «после делегирования». Run `git -C "<repo>" diff HEAD --stat`.
      - When `HEAD` is still unborn: check `git -C "<repo>" symbolic-ref --short HEAD` against `branch` and skip `show`/`log`/`diff HEAD`.
    - Always check `git -C "<repo>" -c core.quotePath=false status --short --untracked-files=normal`: compare against `uncommitted_paths` from launch. Flag new uncommitted edits/untracked files left behind, any delegate commit touching `uncommitted_paths`, and any completion-boundary violation (e.g., `docs/superpowers/` removed).
  - When `is_git` is `false`: inspect files named by `report.md` and the plan directly under `<repo>` and note that git history is unavailable.
- **Close the delegated tab:**
  - Skip if `no-close`/`keep-open` (or «не закрывай вкладки») or if `closed_at` is already non-null.
  - Otherwise run `<runner> close --run "<run_dir>" --json` (exact `run_dir`, never `latest`, never `--force`). Surface `closed`, `already_closed`, `left_open`, `failed` (or non-zero exit error) verbatim without dropping the audit.
- **Deliver the critical audit in Russian (3 parts):**
  1. **Итог и вкладка:** `run_id`, `tab_title` (if present), режим (`subagent`/`native`), ветка (или «не git»), число коммитов делегирования (и отдельно «после делегирования», если есть), статус закрытия вкладки.
  2. **Оценка выполнения плана** (only items needing no decision):
     - Коротко: что выполнено по плану и итоги проверок/тестов.
     - **Предупреждения:** отсутствующий `report.md`, незакоммиченные остатки, пересечения с `uncommitted_paths`, смена/перезапись ветки, нарушенные границы завершения (удалённые `docs/superpowers/`).
     - **Без вопросов:** обоснованно отложенные мелочи (если не требуют действий).
  3. **Первый вопрос:** «Вопросов: <N>» and question 1 in `SKILL.md` step 5 format. If `N == 0`, state plainly that the implementation matches the plan and session context, and stop.
- **What qualifies as an open question for `delegate`:**
  - Missed, incomplete, or skipped plan task;
  - Divergence from design, architecture, contract, or session rulings;
  - Deferred Minor findings, missing tests, or questionable shortcuts worth fixing now;
  - **Committed** completion-boundary violation that Step 6 can safely fix (e.g. `docs/superpowers/` deleted in a delegate commit → restore via `git show <head>:<path>` and write back).
  - *Not* open questions by themselves (warnings in Part 2 instead, because Step 6 strictly protects all live `git status` paths and never commits or discards them): unexplained uncommitted edits/untracked files left behind, or uncommitted deletions of `docs/superpowers/` — ask about an uncommitted file only if you doubt specific code lines in it (and Step 6 will edit those lines and leave the file uncommitted).
  - Hand off to `SKILL.md` steps 5–6.

### 6.4 Cross-Links, Docs, and Contract Tests

- Update `skills/delegate/SKILL.md`:
  - Pass `--title "<title>"` in launch command; describe tab label as `dl: <тема>`.
  - Point to `/herdr-review:done` in section 6 completion reminder and section 7 (`Later`) for auditing + closing finished delegations, while keeping `<runner> close --kind delegate` for plain tab closing.
- Update `skills/review/SKILL.md` and `skills/design-review/SKILL.md`:
  - Pass `--title "<title>"` in launch/prepare commands; update tab label descriptions (`rv <тема>: orch`, `dr: <тема>` / `dr <тема>: <профиль>`).
- Update `README.md` and `tests/SMOKE.md` to cover semantic tab names, `--title`, single-vs-multi model rule, delegate `report.md`, `report --kind any`, and universal `/herdr-review:done`.
- Update `tests/unit/test_plugin.py`:
  - Keep verifying `skills/done/SKILL.md` < `AGY_SKILL_MAX_BYTES` and `agy plugin validate --strict` (which stages `skills/**/*`, including `skills/done/references/*.md`).
  - Update `test_done_skill_contract` and `test_done_walkthrough_safety` to check `SKILL.md` + `references/review.md` and add contract checks for `references/delegate.md` (live status check on `delegated`, explicit confirmation before `run finish`, no `herdr` direct calls, no `--force`, read-only until confirmation, non-git support).
  - Verify bash-block hygiene across `references/*.md` as well as `SKILL.md`.

## 7. What's Left to the Builder

- Exact helper function signatures, internal module placement inside `herdr_review/session.py` / `herdr_review/report.py`, and timestamp parsing helper reuse (`status._parse_iso` vs local parser).
- Exact list of unit test cases and bats integration test updates across `test_launch.py`, `test_delegate.py`, `test_design_review.py`, `test_runner_close.py`, `test_runner_start.py`, `test_report.py`, `test_cli.py`, `test_prompts.py`, and `tests/bats/`.
- Exact Russian phrasing of CLI summary lines, ambiguity messages, and `delegate.md` report template headings (as long as they match the contracts in Sections 5 and 6).
- Version bump and `CHANGELOG.md` entry if released as a new minor version (leave version unchanged unless explicitly requested in the implementation plan).
