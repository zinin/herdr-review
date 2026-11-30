# Antigravity (`agy`) Plugin Host Adaptation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `/herdr-review:review` and `/herdr-review:auto-decide` install and run natively from Antigravity CLI (`agy`) inside a `herdr` pane with the same UX as Claude Code.

**Architecture:** Add a native `.antigravity-plugin/plugin.json` manifest kept in metadata/version parity with `.claude-plugin/plugin.json` and `herdr_review/__init__.py`, update both shared `SKILL.md` files inline for `agy`'s runtime (`<skills>` path resolution, stateless shells, `BypassSandbox: true`, `ask_question`, and backgrounded >10 s commands), and pin everything with unit tests (including live `agy plugin validate --strict --json`) plus updated `README.md` and `tests/SMOKE.md`. The Python CLI (`herdr_review/*.py`, `bin/herdr-review`) stays unchanged.

**Tech Stack:** JSON plugin manifests, Markdown Agent Skills (`SKILL.md`), Python 3.11+ `unittest`, `agy plugin validate --strict --json`.

**Spec:** `docs/superpowers/specs/2026-11-30-agy-plugin-design.md`

## Global Constraints

- Zero changes to Python product code (`herdr_review/*.py`, `bin/herdr-review`) or participant prompts (`prompts/*.md`).
- Zero regressions to Claude Code, Grok, Codex, or OpenCode host behavior.
- No root `plugin.json`, no root `hooks.json`, and no plugin `rules/AGENTS.md`.
- `.antigravity-plugin/plugin.json` must use `"$schema": "https://antigravity.google/schemas/v1/plugin.json"` and stay in parity with `.claude-plugin/plugin.json` (`name`, `displayName`, `version`, `description`, `author`, `repository`, `license`, `keywords`) and `herdr_review/__init__.py` (`__version__`).
- Every `skills/*/SKILL.md` body must stay strictly below `agy`'s 24,000-byte load limit.
- `BypassSandbox: true` guidance in skills must be qualified by sandbox / parameter availability so non-sandboxed `agy` sessions are not told to pass a nonexistent parameter.
- Do not stage untracked developer files (`.mcp.json`, local `docs/*`); always `git add` explicit task files only.

## Review Focus

1. **Manifest / package version or metadata drift:** future releases bumping `herdr_review/__init__.py` or `.claude-plugin/plugin.json` without updating `.antigravity-plugin/plugin.json` → pinned by Task 1 (`ManifestTest.test_manifest_schema_and_three_way_parity`).
2. **Untracked local `.mcp.json` poisoning strict validation vs tracked plugin cleanliness:** running `agy plugin validate --strict` directly on a developer checkout containing an untracked `.mcp.json` fails on that local file, while a real tracked warning must still fail → pinned by Task 1 (`AgyValidateTest.test_agy_plugin_validate_strict_passes` validates a temp snapshot of git-tracked files plus live `.antigravity-plugin/` and `skills/`).
3. **Non-executable `bin/herdr-review` or oversized `SKILL.md`:** `agy` does not put plugin `bin/` on `PATH` and truncates `SKILL.md` bodies over 24,000 bytes → pinned by Task 1 (`ManifestTest.test_runner_executable_and_skill_frontmatter_and_size`).
4. **Cross-call `$HR` / shell-wrapper leakage or dropped `agy` confirmation-dialog guards:** leaving `$HR` or `${HERDR_REVIEW_RUN:-latest}` breaks `agy`'s stateless `run_command` and prefix permission rules, while accidental edits could drop the `v0.7.0` dialog guards → pinned by Task 2 (`SkillAgyContractTest`).
5. **Unqualified `BypassSandbox` or misleading Antigravity App claims:** unconditional `BypassSandbox: true` confuses non-sandboxed `agy` sessions, and failing to state CLI-in-`herdr` only misleads Antigravity App users → pinned by Task 2 (`SkillAgyContractTest`) and Task 3 (`DocsAgyContractTest`).

## File Structure

| File | Action | Responsibility |
|---|---|---|
| `.antigravity-plugin/plugin.json` | Create | Native Antigravity plugin manifest (`$schema`, metadata, `suggestedPrompts`) |
| `.claude-plugin/plugin.json` | Modify | Align `keywords` with `.antigravity-plugin/plugin.json` (`agent-skills`, `antigravity`, `claude-code`, `herdr`, `code-review`, `multi-model`) |
| `skills/review/SKILL.md` | Modify | Cross-host launcher skill updated for `agy` (literal `<runner>`, `BypassSandbox`, `ask_question`, pagination scope, background wait) |
| `skills/auto-decide/SKILL.md` | Modify | Cross-host auto-decide skill updated for `agy` (literal `<runner>`, `status --json` without shell expansion, `BypassSandbox`, background wait) |
| `tests/unit/test_plugin.py` | Create | Unit tests for plugin layout, manifest parity, skill frontmatter/contracts, live `agy plugin validate --strict --json`, and docs contracts |
| `README.md` | Modify | Document Antigravity CLI (`agy`) install, usage, external plans (Antigravity artifacts), and CLI-in-`herdr`-only boundary |
| `tests/SMOKE.md` | Modify | Add item 16 for real-`herdr` smoke verification from an `agy` host session |

---

### Task 1: Native Antigravity Plugin Manifest and Validation Tests

**Files:**
- Create: `.antigravity-plugin/plugin.json`
- Modify: `.claude-plugin/plugin.json:1-14`
- Create: `tests/unit/test_plugin.py`

**Interfaces:**
- Consumes: `herdr_review.PACKAGE_ROOT` (`Path`), `herdr_review.__version__` (`str`), `.claude-plugin/plugin.json`.
- Produces: `.antigravity-plugin/plugin.json`; `tests/unit/test_plugin.py` exporting `ManifestTest`, `AgyValidateTest`, and helper `stage_plugin_snapshot(dest: Path) -> Path` (copies tracked working-tree files plus live `.antigravity-plugin/` and `skills/` into `dest` so `agy plugin validate --strict` ignores untracked personal files like `.mcp.json`).

- [ ] **Step 1: Write the failing manifest and validation tests in `tests/unit/test_plugin.py`**

```python
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from herdr_review import PACKAGE_ROOT, __version__

AGY_SCHEMA = "https://antigravity.google/schemas/v1/plugin.json"
EXPECTED_SKILLS = ["auto-decide", "review"]
SHARED_FIELDS = ("name", "displayName", "version", "description", "author", "repository", "license", "keywords")
AGY_SKILL_MAX_BYTES = 24_000


def stage_plugin_snapshot(dest: Path) -> Path:
    """Copy tracked working-tree files plus live .antigravity-plugin/ and skills/ into dest."""
    rels: set[Path] = set()
    if (PACKAGE_ROOT / ".git").exists():
        out = subprocess.check_output(["git", "ls-files", "-z"], cwd=PACKAGE_ROOT)
        rels.update(Path(p.decode("utf-8")) for p in out.split(b"\x00") if p)
    for sub in (".antigravity-plugin", "skills"):
        root = PACKAGE_ROOT / sub
        if root.is_dir():
            for p in root.rglob("*"):
                if p.is_file() and "__pycache__" not in p.parts:
                    rels.add(p.relative_to(PACKAGE_ROOT))
    for rel in sorted(rels):
        src = PACKAGE_ROOT / rel
        if src.is_file():
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
    return dest


class ManifestTest(unittest.TestCase):
    def test_plugin_layout_has_native_manifest_and_no_unwanted_root_files(self):
        self.assertTrue((PACKAGE_ROOT / ".antigravity-plugin" / "plugin.json").is_file())
        self.assertFalse((PACKAGE_ROOT / "plugin.json").exists())
        self.assertFalse((PACKAGE_ROOT / "hooks.json").exists())
        self.assertFalse((PACKAGE_ROOT / "rules" / "AGENTS.md").exists())

    def test_manifest_schema_and_three_way_parity(self):
        agy = json.loads((PACKAGE_ROOT / ".antigravity-plugin" / "plugin.json").read_text(encoding="utf-8"))
        claude = json.loads((PACKAGE_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(agy.get("$schema"), AGY_SCHEMA)
        self.assertEqual(agy.get("version"), __version__)
        self.assertEqual(claude.get("version"), __version__)
        for field in SHARED_FIELDS:
            self.assertTrue(agy.get(field), f"missing or empty field: {field}")
            self.assertEqual(agy.get(field), claude.get(field), f"mismatch on {field}")
        self.assertIn("agent-skills", agy["keywords"])
        self.assertIn("antigravity", agy["keywords"])
        prompts = agy.get("suggestedPrompts")
        self.assertIsInstance(prompts, list)
        self.assertTrue(prompts and all(isinstance(p, str) and p.strip() for p in prompts))

    def test_runner_executable_and_skill_frontmatter_and_size(self):
        runner = PACKAGE_ROOT / "bin" / "herdr-review"
        self.assertTrue(runner.is_file())
        self.assertTrue(os.access(runner, os.X_OK), "bin/herdr-review must be executable")
        actual_skills = sorted(p.name for p in (PACKAGE_ROOT / "skills").iterdir() if p.is_dir())
        self.assertEqual(actual_skills, EXPECTED_SKILLS)
        for skill in EXPECTED_SKILLS:
            text = (PACKAGE_ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
            m = re.match(r"^---\n(.*?)\n---\n(.*)", text, re.S)
            self.assertIsNotNone(m, f"{skill}: missing YAML frontmatter")
            fm, body = m.group(1), m.group(2)
            nm = re.search(r"^name:\s*(\S+)\s*$", fm, re.M)
            dm = re.search(r"^description:\s*(.+)$", fm, re.M)
            self.assertIsNotNone(nm)
            self.assertEqual(nm.group(1), skill)
            self.assertTrue(dm and dm.group(1).strip())
            self.assertLess(len(body.encode("utf-8")), AGY_SKILL_MAX_BYTES)


class AgyValidateTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("agy"), "agy binary not on PATH")
    def test_agy_plugin_validate_strict_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = stage_plugin_snapshot(Path(tmp)) if (PACKAGE_ROOT / ".git").exists() else PACKAGE_ROOT
            proc = subprocess.run(
                ["agy", "plugin", "validate", "--strict", "--json", str(snap)],
                capture_output=True, text=True, check=False,
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data.get("manifest"), ".antigravity-plugin/plugin.json")
        self.assertEqual(data.get("name"), "herdr-review")
        comp = data.get("components") or {}
        self.assertEqual(comp.get("skills"), 2)
        self.assertEqual(comp.get("hooks"), 0)
        bad = [f for f in data.get("findings") or [] if f.get("severity") in ("error", "warning")]
        self.assertEqual(bad, [])
```

- [ ] **Step 2: Run the new tests to verify they fail**

Run: `python3 -m unittest tests.unit.test_plugin -v`
Expected: FAIL on `test_plugin_layout_has_native_manifest_and_no_unwanted_root_files`, `test_manifest_schema_and_three_way_parity`, and `test_agy_plugin_validate_strict_passes` because `.antigravity-plugin/plugin.json` does not exist yet.

- [ ] **Step 3: Create `.antigravity-plugin/plugin.json` and align `keywords` in `.claude-plugin/plugin.json`**

Create `.antigravity-plugin/plugin.json` with:
- `"$schema": "https://antigravity.google/schemas/v1/plugin.json"`
- `"name": "herdr-review"`, `"displayName": "Herdr Review"`, `"version": "0.7.0"`
- `"description"`, `"author"`, `"repository"`, `"license"` identical to `.claude-plugin/plugin.json`
- `"keywords": ["agent-skills", "antigravity", "claude-code", "herdr", "code-review", "multi-model"]` (update `.claude-plugin/plugin.json` to the exact same `keywords` array)
- `"suggestedPrompts"`: 2–3 concise realistic prompts (e.g. `"/herdr-review:review default"`, `"/herdr-review:review"`, `"/herdr-review:auto-decide"`).

- [ ] **Step 4: Run tests to verify Task 1 passes**

Run: `python3 -m unittest tests.unit.test_plugin -v`
Expected: PASS (4 tests OK, including live `agy plugin validate --strict --json`).

- [ ] **Step 5: Commit Task 1**

```bash
git add .antigravity-plugin/plugin.json .claude-plugin/plugin.json tests/unit/test_plugin.py
git commit -m "feat: add native Antigravity plugin manifest and validation tests"
```

---

### Task 2: Adapt `review` and `auto-decide` Skills for Antigravity (`agy`)

**Files:**
- Modify: `skills/review/SKILL.md:1-68`
- Modify: `skills/auto-decide/SKILL.md:1-66`
- Modify: `tests/unit/test_plugin.py` (append `SkillAgyContractTest`)

**Interfaces:**
- Consumes: `tests/unit/test_plugin.py` (`PACKAGE_ROOT`, existing test classes); existing test in `tests/unit/test_runner_collect.py:740-742` requiring `` `"orchestrator_confirm": true` `` verbatim in `skills/auto-decide/SKILL.md`.
- Produces: updated `skills/review/SKILL.md` and `skills/auto-decide/SKILL.md`; `SkillAgyContractTest` in `tests/unit/test_plugin.py`.

- [ ] **Step 1: Add failing `SkillAgyContractTest` assertions to `tests/unit/test_plugin.py`**

Append `SkillAgyContractTest` to `tests/unit/test_plugin.py`:

```python
class SkillAgyContractTest(unittest.TestCase):
    def _read(self, skill: str) -> str:
        return (PACKAGE_ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")

    def test_review_skill_supports_agy_host(self):
        text = self._read("review")
        self.assertIn("ask_question", text)
        self.assertIn("BypassSandbox", text)
        self.assertIn("<skills>", text)
        self.assertNotIn("$HR", text)
        self.assertRegex(text, r"(?i)background.*wait|wait.*background|completion notification")
        # Keep existing agy orchestrator safety guard intact.
        self.assertIn("never send an agy orchestrator a prompt with `herdr agent prompt`", text)
        # Use the question tool for all four questions and scope 4-option pagination to capped hosts.
        self.assertRegex(text, r"(?i)all four questions")
        self.assertRegex(text, r"(?i)caps?\s+options|limits?\s+options|4-option limit")

    def test_auto_decide_skill_supports_agy_host(self):
        text = self._read("auto-decide")
        self.assertIn("BypassSandbox", text)
        self.assertIn("<skills>", text)
        self.assertNotIn("$HR", text)
        self.assertNotIn("${HERDR_REVIEW_RUN:-latest}", text)
        self.assertRegex(text, r"(?i)background.*wait|wait.*background|completion notification")
        # Keep existing v0.7.0 agy dialog guard intact (also asserted by test_runner_collect.py).
        self.assertIn('`"orchestrator_confirm": true`', text)

    def test_sandbox_guidance_is_qualified_for_non_sandboxed_sessions(self):
        for skill in EXPECTED_SKILLS:
            text = self._read(skill)
            self.assertRegex(text, r"(?i)when\s+`?BypassSandbox`?\s+is\s+available|if\s+`?BypassSandbox`?\s+is\s+available")
            self.assertIn("$(", text)
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `python3 -m unittest tests.unit.test_plugin.SkillAgyContractTest -v`
Expected: FAIL (missing `ask_question`, `BypassSandbox`, `<skills>`, background-wait guidance, and `$HR` still present).

- [ ] **Step 3: Update `skills/review/SKILL.md` for `agy` compatibility**

Edit `skills/review/SKILL.md` keeping all existing behavior for Claude Code, Grok, Codex, and OpenCode intact while making these targeted changes:
- **Step 1 (Preconditions):**
  - Replace the `$HR` assignment with resolving `<runner>` to a literal absolute path: `<plugin_root>/bin/herdr-review`, two levels up from this skill's `SKILL.md` directory (shown under `<skills>` in Antigravity, or the skill base directory in Claude Code); if that file does not exist, resolve `command -v herdr-review`; if neither exists, say so and stop. Substitute that literal path directly in every subsequent command — never rely on a shell variable persisting across tool calls.
  - Add a short Antigravity sandbox note: when `BypassSandbox` is available on the shell tool (Antigravity's terminal sandbox), pass `BypassSandbox: true` from the first call for all `<runner>` and `herdr` commands, and invoke them directly without `$(...)`, backticks, or redirections so `agy` prefix permission rules apply.
- **Steps 2, 6, 7:** Replace `"$HR"` with `"<runner>"` everywhere (`profiles --json`, `launch ...`, `status --run latest`, `close --run latest`).
- **Step 4 (Without a preset — ask):**
  - Update tool list to: `AskUserQuestion` (Claude Code), `ask_user_question` (Grok), `ask_question` (Antigravity); on a host without one, ask in plain text and take the next message as the answer. State explicitly to use the host's question tool for all four questions (including question 4 `Autodecide` «да / нет»).
  - Update question 1 pagination wording so "at most 4 options per page (paginate)" applies when the question tool caps options (such as Claude Code), whereas hosts without a 4-option limit (such as `agy`'s `ask_question`) show all profiles in one list.
- **Step 6 (Launch):**
  - Add one sentence noting that `launch` can take 15–60 s: if the shell tool moves it to the background (e.g., after 10 s in Antigravity), wait for its completion notification without polling, timers, or reporting early, then handle exit 0 / exit 1 as specified. Keep the `agy` orchestrator error guardrail intact.

- [ ] **Step 4: Update `skills/auto-decide/SKILL.md` for `agy` compatibility**

Edit `skills/auto-decide/SKILL.md` preserving all existing behavior and the `` `"orchestrator_confirm": true` `` guard verbatim:
- **Step 1 (Preconditions):** Same literal `<runner>` path resolution (two levels up from this skill's `SKILL.md` directory — listed in `<skills>` in Antigravity or the skill base directory in Claude Code — else `command -v herdr-review`), substituting the literal path directly instead of `$HR`, plus the same Antigravity sandbox note (when `BypassSandbox` is available on the shell tool, pass `BypassSandbox: true` from the first call for all `<runner>` and `herdr` commands, without `$(...)`, backticks, or redirections).
- **Step 2 (Find the run):** Replace `"$HR" status --run "${HERDR_REVIEW_RUN:-latest}" --json` with `"<runner>" status --json` (which natively checks `HERDR_REVIEW_RUN`, else `latest` per repository; pass `--run <dir>` only when the user names a run directory).
- **Steps 3 and 5:** Replace `"$HR"` with `"<runner>"`.
- **Step 4 (Tell the orchestrator):** Keep the `"orchestrator_confirm": true` guard verbatim. Add one sentence noting that if `herdr agent prompt ... --wait` moves to the background (e.g., after 10 s in Antigravity), wait for its completion notification without polling before moving to Step 5.

- [ ] **Step 5: Run plugin tests and related existing tests**

Run: `python3 -m unittest tests.unit.test_plugin tests.unit.test_runner_collect -v`
Expected: PASS (all tests OK, including live `agy plugin validate --strict --json` and `test_the_auto_decide_skill_does_not_type_into_an_agy_dialog`).

- [ ] **Step 6: Commit Task 2**

```bash
git add skills/review/SKILL.md skills/auto-decide/SKILL.md tests/unit/test_plugin.py
git commit -m "feat: adapt review and auto-decide skills for Antigravity (agy)"
```

---

### Task 3: Document Antigravity CLI Host Setup and Smoke Check

**Files:**
- Modify: `README.md:5-50,140-180`
- Modify: `tests/SMOKE.md:1-18`
- Modify: `tests/unit/test_plugin.py` (append `DocsAgyContractTest`)

**Interfaces:**
- Consumes: `.antigravity-plugin/plugin.json`, updated `skills/review/SKILL.md` and `skills/auto-decide/SKILL.md`, `tests/unit/test_plugin.py`.
- Produces: updated `README.md`, updated `tests/SMOKE.md`, `DocsAgyContractTest` in `tests/unit/test_plugin.py`.

- [ ] **Step 1: Add failing `DocsAgyContractTest` assertions to `tests/unit/test_plugin.py`**

Append `DocsAgyContractTest` to `tests/unit/test_plugin.py`:

```python
class DocsAgyContractTest(unittest.TestCase):
    def test_readme_documents_agy_host_install_usage_and_cli_boundary(self):
        text = (PACKAGE_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("agy plugin install https://github.com/zinin/herdr-review", text)
        self.assertIn("Antigravity CLI", text)
        self.assertRegex(text, r"(?i)Antigravity App.*not|not.*Antigravity App|outside herdr")
        self.assertIn("~/.gemini/config/plugins/herdr-review", text)
        self.assertIn("~/.gemini/antigravity-cli/brain/", text)
        self.assertIn("/herdr-review:review", text)
        self.assertIn("/herdr-review:auto-decide", text)

    def test_smoke_checklist_covers_agy_host_launch(self):
        text = (PACKAGE_ROOT / "tests" / "SMOKE.md").read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^16\.")
        self.assertIn("agy plugin install", text)
        self.assertIn("/herdr-review:review", text)
        self.assertIn("/herdr-review:auto-decide", text)
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `python3 -m unittest tests.unit.test_plugin.DocsAgyContractTest -v`
Expected: FAIL (`README.md` lacks `agy plugin install` and CLI-vs-App host docs; `tests/SMOKE.md` has no item 16).

- [ ] **Step 3: Update `README.md` and `tests/SMOKE.md`**

Update `README.md` in the existing terse, concrete style:
- Intro (line 5): include Antigravity CLI (`agy`) alongside Claude Code, Grok, Codex, OpenCode.
- `Install`: add `### Antigravity CLI (agy)` section (between Grok and Codex/OpenCode) covering:
  - `agy plugin install https://github.com/zinin/herdr-review` (or from a local checkout: `agy plugin install /path/to/herdr-review`, or placing directly under `~/.gemini/config/plugins/herdr-review` / `.agents/plugins/herdr-review`).
  - Exposes `/herdr-review:review` and `/herdr-review:auto-decide`.
  - Runs in Antigravity CLI (`agy`) inside a `herdr` pane (`HERDR_ENV=1`), not in Antigravity App (which runs outside `herdr`).
  - In sandboxed modes (`--mode auto`, `--sandbox`), the skills request `BypassSandbox: true` for runner and `herdr` calls; unlike Claude Code, `agy` does not put the plugin's `bin/` on `PATH` (see "The CLI in a shell" to call `herdr-review` directly from a shell pane).
- `Usage -> review`:
  - Update the host command table row to `Claude Code, Grok, Antigravity CLI (agy)` → `/herdr-review:review default`.
  - Update the external `--plan` note (line 163) to mention Antigravity artifacts (e.g. under `~/.gemini/antigravity-cli/brain/`) alongside `~/.claude/plans/`.
- `Usage -> auto-decide` (line 175): note `/herdr-review:auto-decide` works in Claude Code and Antigravity CLI (`agy`).

Update `tests/SMOKE.md`:
- Add item `16.` covering real-`herdr` host verification from an `agy` session inside a `herdr` pane: install with `agy plugin install`, launch via `/herdr-review:review default` in `--mode auto` (confirming `BypassSandbox` and waiting cleanly past the 10 s background cutoff), run `/herdr-review:review` without a preset (4 questions via `ask_question`), check «Как там ревью?», switch a running non-autodecide run with `/herdr-review:auto-decide`, and close with «Закрой вкладки ревью».

- [ ] **Step 4: Run the full verification suite**

Run: `tests/run.sh`
Expected: All unit tests (including `tests.unit.test_plugin`) and bats tests pass with exit code 0.

- [ ] **Step 5: Commit Task 3**

```bash
git add README.md tests/SMOKE.md tests/unit/test_plugin.py
git commit -m "docs: document Antigravity CLI plugin installation, usage, and smoke check"
```
