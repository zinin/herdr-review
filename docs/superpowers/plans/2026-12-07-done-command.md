# `/herdr-review:done` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add `/herdr-review:done` (`skills/done/SKILL.md`), a read-only `herdr-review report` CLI subcommand (`herdr_review/report.py` + `cli.py`), and Phase 5 `{RUN_DIR}/decisions.md` persistence in `prompts/orchestrator.md` so the calling session can critically audit a finished code review against its own context and close the review's leftover herdr tabs.

**Architecture:** `herdr_review/report.py` provides hardened read-only loading of whitelisted run artifacts with a compact `--json` metadata+index view (~2–4 KB) and selective plain-text/JSON retrieval (`--artifact`, repeatable `--review`). `herdr_review/cli.py` wires `herdr-review report` using the exact run-resolution semantics of `status`/`close` (`--kind` defaulting to `None`, zero `herdr` or `HERDR_ENV` dependency). `prompts/orchestrator.md` appends Phase 5 disputed analyses and outcomes (`#N` + `fix-<n>-report.md`) to `{RUN_DIR}/decisions.md`, and `skills/done/SKILL.md` orchestrates bounded artifact reads, read-only `git -C` diff verification, safe tab closure via `close --run "<run_dir>" --json`, and a critical Russian audit.

**Tech Stack:** Python ≥ 3.11 (`unittest`, `argparse`, `os.O_NOFOLLOW`), Bash (`bats`), Agent Skills Markdown (`skills/*/SKILL.md`), `agy plugin validate --strict`.

**Spec:** `docs/superpowers/specs/2026-12-07-done-command-design.md`

## Global Constraints

- Do not bump `__version__` (`0.9.1`) or edit `CHANGELOG.md`.
- Keep `.antigravity-plugin/plugin.json` `suggestedPrompts` at its existing 3 entries (`agy` warns on > 3).
- Do not add new template placeholders to `prompts/orchestrator.md` (`EXPECTED["orchestrator.md"]` in `tests/unit/test_prompts.py` must stay unchanged).
- `skills/done/SKILL.md` must stay under `AGY_SKILL_MAX_BYTES` (`24_000` bytes), resolve `<runner>` via standalone `realpath "<skill_dir>/../../bin/herdr-review"` (symlink-safe) with `command -v herdr-review` fallback, require `BypassSandbox: true` for checking/resolving `<runner>` and running `<runner>`, and contain no `$(`, backticks, `$HR`, `"<runner>"`, or `<`/`>` shell redirections in fenced `bash` blocks.
- `herdr-review report` must be strictly read-only: never check `HERDR_ENV`, never invoke `herdr`, never create or modify `status.json` or `runner.log`, never read `runner.log`, `agy/`, `wrappers/`, or any symlink, and never expose `herdr_socket_path`, `herdr_session`, `reviewers[*].args`, or `env_keys` from `run.json`.
- Every whitelisted artifact read is capped at `MAX_ARTIFACT_BYTES = 1_048_576` (1 MiB) with clean UTF-8 truncation and explicit truncation signaling.
- `skills/done/SKILL.md` must be strictly read-only on the repository (no file edits, commits, reverts, or mutating git commands) and must never close tabs when `phase != "finished"`, when `closed_at` is already set, or when `no-close`/`keep-open` was requested.
- Test runner for the repository is `tests/run.sh` (`python3 -m unittest discover -s tests/unit -t . -v` and `bats tests/bats`).

## Review Focus

1. **Multi-byte UTF-8 truncation at `MAX_ARTIFACT_BYTES` (1 MiB):** A Cyrillic/UTF-8 artifact exceeding 1,048,576 bytes whose cutoff lands mid-codepoint must truncate cleanly at a valid UTF-8 boundary (no trailing `\ufffd`), set `truncated: True` in JSON, and append `[truncated at 1048576 bytes]` in plain text. *(Pinned in Task 1.)*
2. **Symlinked `reviews/` or `plan/` directories and symlinked leaf artifacts:** A symlinked subdirectory (`reviews -> /etc`) or symlinked leaf (`plan/p.md -> outside`, `report.md -> outside`) must be silently excluded from the index and refused on explicit `--artifact`/`--review` reads without leaking external files or crashing `build_report_index`. *(Pinned in Task 1.)*
3. **Malformed/missing `run.json`, quoted/renamed `uncommitted` lines, and non-staged `plan` values:** Missing `run.json` must default `run_kind` to `"review"` and optional fields to `None`; `uncommitted` lines such as `R  "old name.txt" -> "new name.txt"` and `?? "my notes/"` must extract cleanly into deduplicated `uncommitted_paths`; `artifacts.plan` must be `None` when `run.json["plan"]` is free text or an in-repo path with no `<run_dir>/plan/` file. *(Pinned in Task 1.)*
4. **Path traversal or invalid selectors in `--review` and `--artifact`:** Inputs like `--review ../run`, `--review a/b`, `--artifact fix-report:../status`, or `--artifact fix-task:bogus` must raise `RunnerError` (exit 1) and never touch paths outside `reviews/` or top-level `fix-*` files. *(Pinned in Task 1 & Task 2.)*
5. **`fix_tasks` header extraction edge cases:** Task files using CRLF (`\r\n`), missing `## Files changed during the review`, or empty files must extract cleanly without crashing, stripping the boilerplate section on both LF and CRLF and falling back to full bounded content when the heading is absent. *(Pinned in Task 1.)*

---

## File Structure

| File | Action | Responsibility |
|---|---|---|
| `herdr_review/report.py` | Create | Hardened read-only artifact discovery, 1 MiB UTF-8-safe reading, `fix_tasks` header extraction, `decisions_expected` detection, `uncommitted_paths` extraction, JSON index/artifact/review builders, and plain-text formatters. |
| `herdr_review/cli.py` | Modify | Add `report` subparser (`--run`, `DIR`, `--kind`, mutually exclusive `--artifact`/`--review`, `--json`), `cmd_report`, and `dispatch` wiring. |
| `prompts/orchestrator.md` | Modify | Phase 5 `{RUN_DIR}/decisions.md` persistence (write-before-wait/apply, append-preserve, `#N` + `fix-<n>-report.md`, «стоп» & fixer-failure stubs, Red Flags row). |
| `skills/done/SKILL.md` | Create | `/herdr-review:done` Agent Skill: preconditions, argument parsing, compact `report --json`, phase gate, selective artifact/review reads, `git -C` attribution rules, `close --run ... --json`, and critical Russian audit. |
| `skills/review/SKILL.md` | Modify | Cross-reference `/herdr-review:done` in `## 7. Later` while preserving tab-only `close`. |
| `README.md` | Modify | Update skill count (4 → 5), install sections (Grok, `agy`, Codex, OpenCode symlink), Usage `### done`, CLI `herdr-review report`, and `decisions.md` run artifact note. |
| `tests/SMOKE.md` | Modify | Add checklist item 20 for `/herdr-review:done`, `herdr-review report`, and `decisions.md`. |
| `tests/unit/test_report.py` | Create | Unit tests for `herdr_review/report.py` (including all 5 Review Focus cases). |
| `tests/unit/test_cli.py` | Modify | Parser and `cmd_report` unit tests (exit codes 0/1/2, resolution parity, read-only guarantee). |
| `tests/bats/report.bats` | Create | End-to-end CLI smoke tests for `herdr-review report`. |
| `tests/unit/test_prompts.py` | Modify | Prompt contract tests for `{RUN_DIR}/decisions.md` rules in `prompts/orchestrator.md`. |
| `tests/unit/test_plugin.py` | Modify | Register `"done"` in `EXPECTED_SKILLS`, update `AgyValidateTest` skill count to 5, add `test_done_skill_contract`, extend `DocsAgyContractTest`. |

---

### Task 1: Read-Only Artifact Engine (`herdr_review/report.py`)

**Files:**
- Create: `herdr_review/report.py`
- Test: `tests/unit/test_report.py`

**Interfaces:**
- Consumes:
  - `herdr_review.gitutil.status_paths(line: str) -> list[str]`
  - `herdr_review.pool.RunnerError`
  - `herdr_review.session.SessionError`, `herdr_review.session.spec_for(kind_or_run) -> RunKindSpec`
  - `herdr_review.status.RunStatus`
- Produces (consumed by Task 2 `herdr_review/cli.py`):
  - `MAX_ARTIFACT_BYTES: int = 1_048_576`
  - `TRUNCATION_MARKER: str = f"[truncated at {MAX_ARTIFACT_BYTES} bytes]"`
  - `build_report_index(run_dir: Path, status: RunStatus, run_json: Mapping | None) -> dict`
  - `read_artifact(run_dir: Path, status: RunStatus, run_json: Mapping | None, selector: str) -> dict`
  - `read_reviews(run_dir: Path, status: RunStatus, run_json: Mapping | None, profiles: Sequence[str]) -> dict`
  - `format_default_text(run_dir: Path, status: RunStatus, run_json: Mapping | None) -> str`
  - `format_artifact_text(payload: Mapping) -> str`
  - `format_reviews_text(payload: Mapping) -> str`

- [ ] **Step 1: Write failing unit tests in `tests/unit/test_report.py`**

Create `tests/unit/test_report.py` with `unittest.TestCase` methods asserting:
1. `test_build_report_index_metadata_and_artifacts`: creates a finished `review` run dir with `status.json`, `run.json` (including `herdr_socket_path`, `herdr_session`, `reviewers` with `args`/`env_keys`, `uncommitted` containing ` M a.txt`, `?? "my notes/"`, `R  "old name.txt" -> "new name.txt"`), `orchestrator.md` mentioning `decisions.md`, `report.md`, `issues.md`, `decisions.md`, `plan/spec.md`, `fix-auto-report.md`, `fix-10-report.md`, `fix-2-report.md`, `fix-auto.md`, `fix-10.md`, `fix-2.md` (each with boilerplate after `## Files changed during the review`), and `reviews/claude-opus.md` (`collected`), `reviews/codex.md` (`failed`, `result_ok: False`), `reviews/extra.md` (unlisted in `run.json`). Asserts:
   - `run_dir` is resolved absolute path; `run_kind == "review"`, `decisions_expected is True`;
   - `uncommitted_paths == ["a.txt", "my notes/", "old name.txt", "new name.txt"]`;
   - secret/internal keys (`herdr_socket_path`, `herdr_session`, `reviewers`, `args`, `env_keys`) are absent from top-level output;
   - `artifacts` contains `report`, `issues`, `decisions`, `plan` (`name == "spec.md"`) with exact `bytes` and `lines`;
   - `artifacts["fix_reports"]` and `artifacts["fix_tasks"]` are naturally sorted `["auto", "2", "10"]`, and `fix_tasks` `bytes`/`lines` measure only the compact header before `## Files changed during the review`;
   - `artifacts["reviews"]` is ordered `["claude-opus", "codex", "extra"]` with `state`, `result_ok`, `collected` (`True` only when `state == "collected"`).
2. `test_missing_run_json_and_non_staged_plan`: `run_json=None` defaults `run_kind` to `"review"`, optional fields to `None`, `uncommitted_paths == []`, `decisions_expected is False`; also when `run.json["plan"]` is free text or an in-repo path with no `plan/` directory, `artifacts["plan"]` is `None`. *(Review Focus #3)*
3. `test_read_artifact_single_and_multi_selectors_and_errors`: tests `report`, `issues`, `decisions`, `plan`, `fix-reports`, `fix-report:auto`, `fix-report:2`, `fix-tasks`, `fix-task:2` returning exact schema (`{"run_dir", "artifact", "name", "content", "truncated"}` for single; `{"run_dir", "artifact", "items": [...]}` for multi), verifies `format_artifact_text` renders single verbatim and multi with `--- <name> ---` headers, and asserts `RunnerError` on missing artifact, empty `fix-reports`/`fix-tasks`, unknown selector `"bogus"`, and path-traversal selectors `"fix-report:../status"` / `"fix-task:bogus"`. *(Review Focus #4)*
4. `test_fix_task_header_edge_cases`: verifies `fix-auto.md` with CRLF (`\r\n`) strips `## Files changed during the review` cleanly, `fix-1.md` without that heading returns full text, and an empty `fix-2.md` returns `""` with `bytes == 0, lines == 0`. *(Review Focus #5)*
5. `test_read_reviews_selective_dedup_and_traversal_rejection`: single `--review` formats verbatim, repeated `["codex", "claude-opus", "codex"]` deduplicates preserving order and formats with `--- review: <profile> ---`, missing profile raises `RunnerError` naming available profiles, and traversal profiles (`"../run"`, `"a/b"`, `".."` ) raise `RunnerError`. *(Review Focus #4)*
6. `test_symlink_rejection_leaf_and_directories`: tests (a) `report.md` symlinked to external file, (b) `reviews` directory symlinked to external directory containing `passwd.md`, (c) `plan` directory symlinked outside, (d) `reviews/evil.md` symlinked to external file, (e) FIFO/subdirectory named `issues.md`. Asserts none appear in `build_report_index` and explicit `read_artifact`/`read_reviews` raises `RunnerError`. *(Review Focus #2)*
7. `test_truncation_at_max_artifact_bytes_preserves_utf8_boundary`: writes a `report.md` of repeated 2-byte Cyrillic characters (`"ж" * (MAX_ARTIFACT_BYTES // 2 + 100)`) with a 1-byte ASCII prefix `"a"` so byte `MAX_ARTIFACT_BYTES` splits a 2-byte character; asserts `truncated is True`, `"\ufffd" not in content`, `len(content.encode("utf-8")) <= MAX_ARTIFACT_BYTES`, and `format_default_text` / `format_artifact_text` / `format_reviews_text` append `TRUNCATION_MARKER`. *(Review Focus #1)*
8. `test_format_default_text_present_empty_and_aborted_fallback`: verifies non-empty `report.md` prints verbatim with trailing newline; missing or whitespace-only `report.md` prints `run <run_id>  phase: <phase> — report.md ещё не создан` + `dir: <resolved_run_dir>` (and `abort_reason: <reason>` when present).

- [ ] **Step 2: Run unit tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_report -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'herdr_review.report'`

- [ ] **Step 3: Implement `herdr_review/report.py`**

Implement the module with:
- Constants: `MAX_ARTIFACT_BYTES = 1_048_576`, `TRUNCATION_MARKER = f"[truncated at {MAX_ARTIFACT_BYTES} bytes]"`, regexes `_FIX_REPORT_RE = re.compile(r"^fix-(auto|\d+)-report\.md$")`, `_FIX_TASK_RE = re.compile(r"^fix-(auto|\d+)\.md$")`, `_FIX_ID_RE = re.compile(r"^(?:auto|\d+)$")`, `_FILES_CHANGED_RE = re.compile(r"(?m)^## Files changed during the review[ \t]*\r?$")`.
- Safe UTF-8 boundary truncation helper `_decode_bounded(raw: bytes) -> tuple[str, bool]`: if `len(raw) <= MAX_ARTIFACT_BYTES`, decode directly with `errors="replace"` and return `(text, False)`; else slice `chunk = raw[:MAX_ARTIFACT_BYTES]`, trim any trailing incomplete multi-byte UTF-8 sequence (scan back up to 3 bytes for the last start byte `(b & 0xC0) != 0x80` and drop from it if its encoded length exceeds remaining bytes), decode with `errors="replace"`, and return `(text, True)`.
- Hardened reader `_read_run_file(run_root: Path, *parts: str) -> tuple[str, bool] | None`:
  - Reject empty parts or parts containing `/`, `\`, or equal to `.`/`..`.
  - Walk each intermediate component from `run_root`, checking `os.lstat` / `is_symlink()` and rejecting any symlink (`return None`); for intermediate components require a real directory.
  - Verify `candidate.resolve(strict=True).is_relative_to(run_root)`.
  - Open leaf with `os.open(candidate, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)` (catching `FileNotFoundError`/`NotADirectoryError`/`ELOOP`/`IsADirectoryError` → `return None`; other `OSError` → `raise RunnerError`), verify `stat.S_ISREG(os.fstat(fd).st_mode)` (else close & `return None`), read `MAX_ARTIFACT_BYTES + 1` bytes via `os.fdopen(fd, "rb")`, and return `_decode_bounded(raw)`.
- Helper `_extract_fix_task_head(text: str) -> str`: split at first `_FILES_CHANGED_RE` match (if found, take prefix stripped of trailing whitespace/newlines; else keep full `text`).
- Helper `_plan_filename(run_root: Path, run_json: Mapping | None) -> str | None`: verify `run_root / "plan"` is a real non-symlink directory inside `run_root`; list safe regular non-symlink filenames inside it; if `run_json` has a string `plan` (which `launch.py` formats as `"<copy_path> (a copy of <source>)"`), extract the basename of the prefix before `" (a copy of "` and prefer it if present in that list, else pick the first sorted filename.
- Validate `fix-report:<id>` and `fix-task:<id>` selectors against `_FIX_ID_RE` before touching disk (rejecting any other `<id>` with `RunnerError`). In `format_artifact_text`, render single items verbatim (with trailing newline and `TRUNCATION_MARKER` if `truncated`) and multi-item payloads (`fix-reports` / `fix-tasks`) as `--- <name> ---\n<content>` blocks joined by blank lines (appending `TRUNCATION_MARKER` per truncated item).
- Helper `_decisions_expected(run_root: Path) -> bool`: read `orchestrator.md` via `_read_run_file(run_root, "orchestrator.md")`; return `res is not None and "decisions.md" in res[0]`.
- Helper `_uncommitted_paths(run_json: Mapping | None) -> list[str]`: iterate string lines in `run_json.get("uncommitted")` (if list), call `gitutil.status_paths(line)`, deduplicate preserving order.
- Helper `_reviewer_meta(status: RunStatus) -> dict[str, dict]`: map `profile -> {"state": a.get("state"), "result_ok": bool(a.get("result_ok")), "collected": a.get("state") == "collected"}` over `status.agents_by_role("reviewer").values()`.
- Public functions matching the Interfaces block above: `build_report_index`, `read_artifact`, `read_reviews`, `format_default_text`, `format_artifact_text`, `format_reviews_text`. Never read `runner.log`, `agy/`, `wrappers/`; never include `herdr_socket_path`, `herdr_session`, `reviewers`, `args`, or `env_keys` from `run.json`.

- [ ] **Step 4: Run unit tests to verify they pass**

Run: `python3 -m unittest tests.unit.test_report -v`
Expected: PASS (all tests in `test_report.py` green)

- [ ] **Step 5: Commit**

```bash
git add herdr_review/report.py tests/unit/test_report.py
git commit -m "feat(report): add hardened read-only run artifact reader"
```

---

### Task 2: Wire `herdr-review report` into CLI and BATS Tests

**Files:**
- Modify: `herdr_review/cli.py:108-125,535-565,640-665`
- Modify: `tests/unit/test_cli.py`
- Create: `tests/bats/report.bats`

**Interfaces:**
- Consumes from Task 1 (`herdr_review.report`):
  - `build_report_index(run_dir: Path, status: RunStatus, run_json: Mapping | None) -> dict`
  - `read_artifact(run_dir: Path, status: RunStatus, run_json: Mapping | None, selector: str) -> dict`
  - `read_reviews(run_dir: Path, status: RunStatus, run_json: Mapping | None, profiles: Sequence[str]) -> dict`
  - `format_default_text(run_dir: Path, status: RunStatus, run_json: Mapping | None) -> str`
  - `format_artifact_text(payload: Mapping) -> str`
  - `format_reviews_text(payload: Mapping) -> str`
- Produces (consumed by Task 4 `skills/done/SKILL.md` and Task 5 docs):
  - CLI command: `herdr-review report [DIR] [--run DIR] [--kind {review,design-review,delegate}] [--artifact NAME | --review PROFILE ...] [--json]`
  - `cmd_report(args: argparse.Namespace, environ: Mapping[str, str]) -> int`

- [ ] **Step 1: Write failing unit tests in `tests/unit/test_cli.py`**

Add a `ReportCliTest(unittest.TestCase)` (or extend existing CLI test classes) in `tests/unit/test_cli.py` asserting:
1. `test_report_parser_flags_and_errors`:
   - `["report"]` parses with `kind is None`, `artifact is None`, `review is None`, `json is False`;
   - `["report", "latest", "--kind", "review", "--json"]` and `["report", "--run", "/r", "--review", "a", "--review", "b"]` parse cleanly (`review == ["a", "b"]`);
   - `["report", "--kind", "bogus"]` raises `SystemExit` with code `2`;
   - `["report", "--artifact", "issues", "--review", "codex"]` raises `SystemExit` with code `2`.
2. `test_cmd_report_resolution_parity_and_read_only`:
   - Bare `report` resolves `latest` (code review), printing `report.md` in text mode and compact metadata+index in `--json`;
   - Explicit `<design-review-dir>` succeeds with default `--kind=None`, and fails with exit `1` when `--kind review` is passed;
   - `HERDR_REVIEW_RUN=<run_dir>` is honored when `--kind` is omitted;
   - Corrupt/missing `status.json` exits `1`;
   - Works with empty `environ` (no `HERDR_ENV`, missing `HERDR_REVIEW_CONFIG`), never invokes `Herdr`, never creates `runner.log`, and leaves `status.json` byte-for-byte unchanged.
3. `test_cmd_report_artifact_and_review_modes`:
   - `--artifact issues` prints plain text; `--artifact issues --json` prints valid JSON with `content` and `truncated`;
   - `--review codex` prints plain text; `--review codex --json` prints valid JSON with `reviews.codex`;
   - Missing `--artifact` or traversal `--review ../run` exits `1` with error on stderr.

- [ ] **Step 2: Run new CLI unit tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_cli.ReportCliTest -v`
Expected: FAIL (`invalid choice: 'report'` from `argparse`)

- [ ] **Step 3: Implement `report` subcommand in `herdr_review/cli.py`**

In `herdr_review/cli.py`:
- Import `build_report_index`, `format_artifact_text`, `format_default_text`, `format_reviews_text`, `read_artifact`, `read_reviews` from `.report`.
- In `build_parser()` (right after `status`):
  - `p = sub.add_parser("report", help="show a run's report, metadata index, or individual artifacts")`
  - `p.add_argument("run_pos", nargs="?", metavar="DIR", help="run directory or 'latest'")`
  - `p.add_argument("--run", help="run directory or 'latest' (default: $HERDR_REVIEW_RUN, else latest)")`
  - `p.add_argument("--kind", choices=tuple(RUN_KINDS), help="run kind when resolving latest")`
  - Mutually exclusive group: `--artifact` (help: `artifact to print: report, issues, decisions, plan, fix-reports, fix-report:<id>, fix-tasks, fix-task:<id>`) and `--review` (`action="append"`, metavar `PROFILE`, help: `reviewer profile to print (repeatable)`).
  - `p.add_argument("--json", action="store_true")`
- Implement `cmd_report(args: argparse.Namespace, environ: Mapping[str, str]) -> int`:
  - Resolve `run_dir = resolve_status_run_dir(status_run_spec(args), environ, Path.cwd(), kind=args.kind)`.
  - Load `RunStatus.load(run_dir)` (converting `StatusError` to `RunnerError`).
  - Load `run_json = _read_run_json(run_dir)` and validate `_run_kind_from_data(run_json)` (matching `cmd_status`).
  - Dispatch cleanly on `args.artifact`, `args.review`, `args.json`, or default text, printing via `print(..., end="")` for already-newline-terminated text formatters and `json.dumps(..., ensure_ascii=False, indent=2)` for `--json`, returning `0`.
- Wire `if args.cmd == "report": return cmd_report(args, environ)` in `dispatch()`.

- [ ] **Step 4: Run CLI unit tests to verify they pass**

Run: `python3 -m unittest tests.unit.test_cli -v`
Expected: PASS

- [ ] **Step 5: Write and run BATS end-to-end tests in `tests/bats/report.bats`**

Create `tests/bats/report.bats` loading `helpers` with `setup_env`/`teardown_env`, covering:
- `report` with no runs yet → exit `1` (`no runs`);
- `report --kind bogus` → exit `2`;
- `report` after `launch` before `report.md` exists → exit `0`, prints `report.md ещё не создан`;
- `report` after writing `report.md`, `issues.md`, `decisions.md`, `fix-auto-report.md`, `fix-auto.md`, and `reviews/codex.md`:
  - default text prints `report.md`;
  - `--json` returns metadata + `artifacts` index (with `decisions_expected == True`, `fix_reports`, `fix_tasks`, `reviews`);
  - `--artifact decisions` and `--artifact fix-tasks` print expected text without boilerplate;
  - `--review codex` prints the review;
  - works with `unset HERDR_ENV` (read-only outside herdr).

Run: `bats tests/bats/report.bats`
Expected: PASS (all bats tests green)

- [ ] **Step 6: Commit**

```bash
git add herdr_review/cli.py tests/unit/test_cli.py tests/bats/report.bats
git commit -m "feat(cli): add read-only herdr-review report subcommand"
```

---

### Task 3: Orchestrator Prompt Persistence of `{RUN_DIR}/decisions.md`

**Files:**
- Modify: `prompts/orchestrator.md:79-174`
- Modify: `tests/unit/test_prompts.py`

**Interfaces:**
- Consumes: existing `{RUN_DIR}` placeholder in `prompts/orchestrator.md` (no placeholder set changes).
- Produces: `{RUN_DIR}/decisions.md` contract consumed by Task 1 (`report.py` `decisions_expected` + `--artifact decisions`) and Task 4 (`skills/done/SKILL.md`).

- [ ] **Step 1: Write failing prompt tests in `tests/unit/test_prompts.py`**

Add `test_orchestrator_persists_phase_5_decisions_to_decisions_md` in `tests/unit/test_prompts.py` calling `render_orchestrator(RUN_DIR="/run")` and asserting:
- `"/run/decisions.md"` appears in Phase 4 failure path, Phase 5, and Red Flags;
- `"## [Спорное i/D] #N <title>"` (linking to `issues.md` issue number `#N`);
- explicit append-without-overwrite instruction (e.g. `"append to the end of"` / `"preserving all previous entries"` / `"never overwrite"`);
- write-before-wait durability (writing analysis block before `run notify` / ending turn and before applying in autodecide, then appending `### Итог` after settling);
- `### Итог` template contains `"Правка:"` referencing `"fix-<n>-report.md"` and `"без правки"`;
- «стоп» handling appends `отложено по «стоп»` for current and remaining disputed issues;
- fixer failure in Phase 4 (`D > 0`) or mid-Phase 5 appends `### Итог: не разобрано — <причина>` for remaining unsettled disputed issues;
- Red Flags table includes a row against skipping `/run/decisions.md` in Phase 5;
- `test_placeholder_sets` continues to pass unchanged.

- [ ] **Step 2: Run prompt tests to verify the new test fails**

Run: `python3 -m unittest tests.unit.test_prompts.PromptTemplatesTest.test_orchestrator_persists_phase_5_decisions_to_decisions_md -v`
Expected: FAIL (`'/run/decisions.md' not found`)

- [ ] **Step 3: Update `prompts/orchestrator.md`**

In `prompts/orchestrator.md`:
- In Phase 4 (line 83, failed fixer): when `D > 0` and fixer fails before Phase 5, instruct the orchestrator to append a stub entry `## [Спорное j/D] #N <title>` + `### Итог: не разобрано — <причина>` to `{RUN_DIR}/decisions.md` for each disputed issue before going to Phase 6.
- In Phase 5:
  - Update the disputed heading template to `## [Спорное i/D] #N <title>` where `#N` is the issue number in `issues.md`.
  - Instruct the orchestrator to **always append to the end of `{RUN_DIR}/decisions.md`, preserving all previous entries (never overwrite earlier sections)**:
    - Immediately after presenting the analysis (before `run notify` / ending the turn in interactive mode; before applying the decision in `autodecide` mode, including `### Проверка решения`), append the analysis block to `{RUN_DIR}/decisions.md`.
    - Once the issue is settled (and applied if not «не исправлять»), append `### Итог` beneath it with `Решение: <пользователь / autodecide / единственный адекватный вариант> — <выбранный вариант / «не исправлять»>.`, optional `Пометка «под вопросом»: <причина>`, and `Правка: <fix-<n>-report.md — hash коммита | fix-<n>-report.md — применено, не закоммичено: причина | fix-<n>-report.md — не применено: причина | без правки>.`.
    - On «стоп»: append `### Итог` (`отложено по «стоп» (рекомендация: Вариант X)`) to the current issue and append stub entries (`## [Спорное j/D] #N <title>` + `### Итог: отложено по «стоп» (рекомендация: Вариант X)`) for every remaining disputed issue.
    - On fixer failure mid-Phase 5: append `### Итог: не разобрано — <причина>` stubs for every remaining unsettled disputed issue before going to Phase 6.
    - Note that when `D = 0`, `{RUN_DIR}/decisions.md` is not created.
- In `## Red flags`: add a row `| Skipping {RUN_DIR}/decisions.md in Phase 5 or overwriting earlier entries | Append each disputed analysis before waiting/applying, then append its ### Итог (and stubs on «стоп» or fixer failure), preserving all previous entries. |`.

- [ ] **Step 4: Run all prompt tests to verify they pass**

Run: `python3 -m unittest tests.unit.test_prompts -v`
Expected: PASS (including `test_placeholder_sets`)

- [ ] **Step 5: Commit**

```bash
git add prompts/orchestrator.md tests/unit/test_prompts.py
git commit -m "feat(prompt): persist Phase 5 disputed decisions to decisions.md"
```

---

### Task 4: New Agent Skill `skills/done/SKILL.md`, `skills/review/SKILL.md` Cross-Link, and Plugin Contract Tests

**Files:**
- Create: `skills/done/SKILL.md`
- Modify: `skills/review/SKILL.md:70-74`
- Modify: `tests/unit/test_plugin.py:15,103,110-240`

**Interfaces:**
- Consumes:
  - Task 2 CLI: `<runner> report --kind review --json`, `<runner> report --run "<run_dir>"`, `--artifact report|issues|decisions|plan|fix-reports|fix-tasks|fix-report:<id>|fix-task:<id>`, `--review "<profile>"`, and `<runner> close --run "<run_dir>" --json`.
  - Task 3 artifact: `{RUN_DIR}/decisions.md` (and `decisions_expected` flag from Task 1).
- Produces:
  - `/herdr-review:done` Agent Skill (`skills/done/SKILL.md`) validated by `tests/unit/test_plugin.py` and `agy plugin validate --strict`.

- [ ] **Step 1: Write failing plugin contract tests in `tests/unit/test_plugin.py`**

Update `tests/unit/test_plugin.py`:
- Add `"done"` to `EXPECTED_SKILLS`: `["auto-decide", "delegate", "design-review", "done", "review"]`.
- Update `AgyValidateTest.test_agy_plugin_validate_strict_passes` expected skill count from `4` to `5`.
- Add `test_done_skill_contract` in `SkillAgyContractTest` asserting `skills/done/SKILL.md`:
  - has valid YAML frontmatter (`name: done`) and body < `AGY_SKILL_MAX_BYTES`;
  - frontmatter `description` explicitly distinguishes tab-only closing (`herdr-review close` / `review` skill) from `/herdr-review:done`;
  - includes `BypassSandbox`, `Available skills`, `realpath`, symlink guidance, and forbids `$HR` / shell wrappers / redirections in bash blocks;
  - calls `<runner> report --kind review --json`, `<runner> report --run "<run_dir>"`, `--artifact issues`, `--artifact decisions`, `--artifact fix-reports`, `--artifact fix-tasks`, `--artifact plan`, `--review`, and `<runner> close --run "<run_dir>" --json`;
  - does **not** invoke `herdr agent read` or `herdr pane read` (no direct `herdr` scrollback dependency);
  - guards `phase != "finished"` (never closes in-progress or `aborted`), skips `close` when `closed_at` is set or `no-close`/`keep-open` requested, and never passes `--force`;
  - notes the post-`run finish` notification race (re-check `report --json` once if `artifacts.report` is missing right after `finished_at`);
  - uses `git -C` for all git commands, audits only hashes in `commits` (separating post-run commits as «после прогона (не фиксер)»), checks `uncommitted_paths`, warns about `worktree` / uncommitted-fix attribution limits, handles lost session context via `description`/`plan`, and explicitly forbids editing files or running mutating git commands.
- Assert `skills/review/SKILL.md` mentions `/herdr-review:done` in `## 7. Later` while preserving `<runner> close --run latest`.

- [ ] **Step 2: Run plugin tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_plugin -v`
Expected: FAIL (`['auto-decide', 'delegate', 'design-review', 'review'] != ['auto-decide', 'delegate', 'design-review', 'done', 'review']`)

- [ ] **Step 3: Create `skills/done/SKILL.md` and update `skills/review/SKILL.md`**

Create `skills/done/SKILL.md` implementing all 7 steps of Spec §5.3 concisely and unambiguously (keeping body well under 24,000 bytes, matching `skills/auto-decide/SKILL.md`'s Preconditions section verbatim, with clean unquoted `<runner>` bash blocks free of `$(`, backticks, `$HR`, `"<runner>"`, and `<`/`>` redirections).

Update `skills/review/SKILL.md` `## 7. Later` to add a bullet pointing users who want to audit what the orchestrator did and close tabs to `/herdr-review:done`, while keeping «Закрой вкладки ревью» → `<runner> close --run latest` intact for tab-only cleanup.

- [ ] **Step 4: Run plugin tests (including `agy plugin validate --strict`) to verify they pass**

Run: `python3 -m unittest tests.unit.test_plugin -v`
Expected: PASS (including `AgyValidateTest.test_agy_plugin_validate_strict_passes` with `skills == 5` and zero errors/warnings)

- [ ] **Step 5: Commit**

```bash
git add skills/done/SKILL.md skills/review/SKILL.md tests/unit/test_plugin.py
git commit -m "feat(skill): add /herdr-review:done audit and tab-cleanup skill"
```

---

### Task 5: Documentation (`README.md`), Smoke Checklist (`tests/SMOKE.md`), and Full Suite Verification

**Files:**
- Modify: `README.md`
- Modify: `tests/SMOKE.md`
- Modify: `tests/unit/test_plugin.py` (`DocsAgyContractTest`)

**Interfaces:**
- Consumes: Task 2 CLI (`herdr-review report`), Task 3 (`decisions.md`), Task 4 (`skills/done/SKILL.md`).
- Produces: Complete user documentation and smoke checklist verified by `DocsAgyContractTest` and `tests/run.sh`.

- [ ] **Step 1: Write failing doc/smoke contract test in `tests/unit/test_plugin.py`**

Add `test_readme_and_smoke_cover_done_and_report` to `DocsAgyContractTest` in `tests/unit/test_plugin.py` asserting:
- `README.md` contains `"five [Agent Skills]"`, `"/herdr-review:done"`, `"skills/done"`, `"~/.agents/skills/herdr-review-done"`, `"herdr-review report"`, `"--artifact"`, `"--review"`, and `"decisions.md"`;
- `tests/SMOKE.md` contains item `^20\.`, `"/herdr-review:done"`, `"herdr-review report"`, `"decisions.md"`, and non-closing guard verification.

- [ ] **Step 2: Run doc contract test to verify it fails**

Run: `python3 -m unittest tests.unit.test_plugin.DocsAgyContractTest.test_readme_and_smoke_cover_done_and_report -v`
Expected: FAIL (`'five [Agent Skills]' not found`)

- [ ] **Step 3: Update `README.md` and `tests/SMOKE.md`**

In `README.md`:
- Intro: change `four [Agent Skills]` to `five [Agent Skills]` and add `done` (audits a finished code review against the current session's context and closes its tabs).
- Install sections:
  - Grok: update to five skills and add `/herdr-review:done` (if `grok` is installed locally, run `grok inspect` to check whether bare `/done` is also exposed; if not installed, document `/herdr-review:done` accurately without claiming an unverified bare `/done`).
  - Antigravity CLI (`agy`): add `/herdr-review:done`.
  - Codex and OpenCode: add `ln -s /path/to/herdr-review/skills/done ~/.agents/skills/herdr-review-done`, `$herdr-review:done` (Codex), and `done` (OpenCode).
- Usage: add `### done — audit a finished review and close its tabs` (host table, optional arguments `<run_dir>`, `no-close`/`keep-open`, free-text focus, read-only guarantee, phase guards, and note that plain tab-only closing stays `herdr-review close`).
- The CLI: add `herdr-review report` examples (`report`, `report --json`, `report --artifact issues`, `report --review codex`, `report --kind design-review`).
- During the run → **The end**: add `decisions.md` alongside `issues.md` and `report.md`.

In `tests/SMOKE.md`:
- Add item `20.` exercising `/herdr-review:done` on an in-progress run (refuses to close, reports status), on a finished run with disputed issues (verifies `decisions.md` populated with `#N` + `fix-<n>-report.md`, `herdr-review report --json` / `--artifact` / `--review`, git diff audit without mutating repo, automatic tab close via `close --run <run_dir> --json`, and `no-close` / already-closed `closed_at` handling).

- [ ] **Step 4: Run the full test suite (`tests/run.sh`)**

Run: `./tests/run.sh`
Expected: PASS — all unit tests (`python3 -m unittest discover -s tests/unit -t . -v`, including `AgyValidateTest` and `DocsAgyContractTest`) and all BATS tests (`bats tests/bats`) exit 0 with zero failures.

- [ ] **Step 5: Commit**

```bash
git add README.md tests/SMOKE.md tests/unit/test_plugin.py
git commit -m "docs: document /herdr-review:done skill and herdr-review report CLI"
```
