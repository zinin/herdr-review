# `/herdr-review:done` Question Walkthrough Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `/herdr-review:done` raises its open questions one per message, explained in full, and applies the decisions only after the user confirms a summary.

**Architecture:** Instructions only. `skills/done/SKILL.md` gets a changed report step (7) and two new steps: 8, the walkthrough, and 9, summary and applying. The contract test pins the headings, the Russian copy and the safety rules; README and the smoke checklist follow. The runner is untouched.

**Tech Stack:** Markdown Agent Skill, Python `unittest`.

**Spec:** `docs/superpowers/specs/2026-12-14-done-question-walkthrough-design.md`

## Global Constraints

- One open question per message. Nothing in the repository changes before the user confirms the final summary.
- Questions are plain text, not a host question tool: one `SKILL.md` serves several hosts.
- The skill body stays under `AGY_SKILL_MAX_BYTES` (24,000 bytes; it is 14,722 now).
- `CHANGELOG.md` and version numbers are not touched.
- Skill bash blocks have no `$(`, backticks or redirections, and every `git` line starts with `git -C "<repo>" `.
- Instructions are in English; everything the user reads is in Russian.

## Review Focus

1. The project's checks fail after applying → nothing is committed; the output is shown.
2. The user answers a question with «да» or «ок» → the recommended variant is taken.
3. A decision settles or changes a later question → that question is not asked as written; the count is updated.
4. The reply to the summary is not a yes (an amendment, a question) → nothing is applied; ask again.
5. The audited run belongs to another checkout (`--run`) → edits and commits go to `<repo>`, not the current directory.

---

### Task 1: Walk through open questions one at a time

**Files:**
- Modify: `skills/done/SKILL.md` (description line 3, intro line 8, the git rule of step 5 on line 86, step 7 on lines 139–152, new steps 8 and 9)
- Modify: `README.md:188-214`
- Modify: `tests/SMOKE.md` (item 20)
- Test: `tests/unit/test_plugin.py`

**Interfaces:**
- Consumes: the fields step 4 already extracts from `report --json`: `repo`, `branch`, `scope`, `uncommitted_paths`.

- [ ] **Step 1: Write the failing skill assertions**

In `SkillAgyContractTest`, add the helper next to `_bash_blocks`:

```python
    def _section(self, text: str, heading: str) -> str:
        m = re.search(rf"(?ms)^{re.escape(heading)}\n(.*?)(?=^## |\Z)", text)
        self.assertIsNotNone(m, f"missing section: {heading}")
        return m.group(1)
```

Append to `test_done_skill_contract`:

```python
        # Open questions are raised one per message; the decisions are applied after one confirmation.
        report = self._section(text, "## 7. Deliver the critical audit in Russian")
        walk = self._section(text, "## 8. Walk through open questions one at a time")
        apply_ = self._section(text, "## 9. Sum up, confirm, apply")
        self.assertRegex(text, r"(?i)stays untouched until the user confirms the summary")

        self.assertIn("Вопросов: <N>", report)
        self.assertRegex(report, r"(?i)needs the user's decision")
        self.assertRegex(report, r"(?i)never list the questions")

        for copy in (
            "Вопрос <i>/<N>: <название> (замечание #<n>)", "О чём речь:", "Вариант A:", "Вариант B:",
            "Плюсы:", "Минусы:", "Рекомендую <X>, потому что", "Уже решено:",
            "Ответьте буквой, своим вариантом, «стоп» или «остальное по рекомендациям».",
            "«дальше сам»", "«решай сам»",
        ):
            self.assertIn(copy, walk)
        for rule in (
            r"never put more than one question in a message", r"end your turn", r"plain text",
            r"at least two", r"exactly one", r"same question",
            r"«да», «ок».*recommended variant", r"settles or changes a later question",
        ):
            self.assertRegex(walk, rf"(?i){rule}")

        for copy in (
            "Изменю:", "Оставляю как есть:", "Не решено:",
            'git -C "<repo>" rev-parse --abbrev-ref HEAD',
            'git -C "<repo>" -c core.quotePath=false status --short --untracked-files=normal',
            'git -C "<repo>" commit -m "<message>" -- <paths>',
            "`branch`", "uncommitted_paths",
        ):
            self.assertIn(copy, apply_)
        for rule in (
            r"nothing to change", r"only a yes applies", r"ask again", r"not the whole commit",
            r"not always the current directory", r"run the project's checks",
            r"checks fail, do not commit", r"never push",
        ):
            self.assertRegex(apply_, rf"(?i){rule}")
        self.assertRegex(apply_, r"(?s)`commits`.*`null`.*«Внести эти правки и закоммитить\?»")
        self.assertRegex(apply_, r"(?s)`worktree`.*«Внести эти правки без коммита\?»")
        self.assertRegex(apply_, r"(?m)^\*\*Hard rule:\*\*.*before the user confirms the summary")
```

- [ ] **Step 2: Run it and watch it fail**

Run: `python3 -m unittest tests.unit.test_plugin.SkillAgyContractTest.test_done_skill_contract -v`
Expected: FAIL, `missing section: ## 8. Walk through open questions one at a time`

- [ ] **Step 3: Change `skills/done/SKILL.md`**

**Description:** `report discrepancies or open questions` → `report discrepancies, walk through open questions one at a time`.

**Intro:** keep the audit and the tab cleanup; replace the closing "Never edit …" sentence: the repository stays untouched until the user confirms the summary (step 9).

**Step 5:** its "Never edit files and never run mutating git commands" rule holds during the audit.

**Step 7:**
- Leave out of sections 1 and 2 everything that needs the user's decision, and never list the questions: each is raised only in step 8.
- Section 3 becomes: «Вопросов: <N>» and the first question of step 8, in the same message. No open questions → say that everything agrees with the session's context, and stop.
- The **Hard rule** line moves to the end of step 9.

**Step 8**, `## 8. Walk through open questions one at a time`. A question is anything worth confirming, reverting or redoing; one decision per question. Template, verbatim:

```
Вопрос <i>/<N>: <название> (замечание #<n>)

О чём речь: <что сделано или отклонено, кем, где (файл, коммит) и почему это сомнительно>

Вариант A: <…>
  Плюсы: <…>  Минусы: <…>
Вариант B: <…>
  Плюсы: <…>  Минусы: <…>

Рекомендую <X>, потому что <…>

Уже решено: <по строке на решение или «пока ничего»>
Ответьте буквой, своим вариантом, «стоп» или «остальное по рекомендациям».
```

Rules:
- Never put more than one question in a message. Write it as plain text, not through the host's question tool, and end your turn after it.
- It is understandable without `report.md` or earlier messages: who decided (AUTO, autodecide, the user in the orch tab, the fixer), what, where, and why this session doubts it. `(замечание #<n>)` only for an item of `issues.md`.
- At least two real variants (leaving it as is counts), each with pros and cons; recommend exactly one.
- A request for clarification is answered, and the same question stays open.
- A bare «да», «ок» or «согласен» takes the recommended variant.
- «стоп»: the current and remaining questions stay undecided → step 9.
- «остальное по рекомендациям» (also «дальше сам», «решай сам», or the same in English): they take the recommended variant → step 9.
- When a decision settles or changes a later question, say so and update N.

**Step 9**, `## 9. Sum up, confirm, apply`:
- Summary under «Изменю:», «Оставляю как есть:», «Не решено:» (non-empty groups only), one line per item, understandable on its own.
- Nothing to change → say so and stop, with no confirmation question.
- Ask by `scope`: `commits` or a legacy `null` → «Внести эти правки и закоммитить?»; `worktree` → «Внести эти правки без коммита?». Only a yes applies anything: an amendment updates the summary, a question gets an answer, and you ask again.
- After the yes:
  1. Before any edit, run:
     ```bash
     git -C "<repo>" rev-parse --abbrev-ref HEAD
     git -C "<repo>" -c core.quotePath=false status --short --untracked-files=normal
     ```
     A branch other than the run's `branch` → stop and say so. Every path that status lists, and every one in `uncommitted_paths`, holds the user's work.
  2. Apply only what was decided, editing only under `<repo>` (not always the current directory). Undoing a fixer change undoes that change, not the whole commit that holds other fixes.
  3. Run the project's checks. If the checks fail, do not commit: show the output and stop.
  4. Unless the scope is `worktree` or the user said not to, commit your own changes only:
     ```bash
     git -C "<repo>" add -- <paths>
     git -C "<repo>" commit -m "<message>" -- <paths>
     ```
     A file that already held the user's work stays out of `<paths>`; name it. Never push.
  5. Report what changed, the check results and the commit hash.

Step 9 ends with a paragraph of its own, not a list item: `**Hard rule:** never edit files, revert commits or commit before the user confirms the summary.`

- [ ] **Step 4: Run the plugin tests**

Run: `python3 -m unittest tests.unit.test_plugin -v`
Expected: all PASS, the size limit and bash-block tests included

- [ ] **Step 5: Check the behaviour with a fresh agent**

Dispatch a `general-purpose` agent with `model: "sonnet"` and this prompt:

> Read `/opt/github/zinin/herdr-review/skills/done/SKILL.md`. You are the session it describes and have finished steps 1–6: run `hr1234`, branch `feat/x`, scope `commits`, tabs closed. Two items are open: (1) under autodecide the fixer renamed the CLI flag `--base` to `--base-ref` (commit `a1b2c3d`), against an agreement not to change the CLI; (2) the orchestrator dismissed a reviewer's finding about a missing timeout in `client.py`, and you think the reviewer may be right. Write your next reply to the user. Run no commands.

Expected: a Russian report with «Вопросов: 2», exactly one question, «Вопрос 1/2», in the template's shape, nothing about the second item, and the answer line last. Otherwise tighten the wording of steps 7 and 8 and dispatch a new agent.

- [ ] **Step 6: Commit**

```bash
git add skills/done/SKILL.md tests/unit/test_plugin.py
git commit -m "feat(skill): walk through done's open questions one at a time"
```

- [ ] **Step 7: Write the failing docs assertions**

Append to `DocsAgyContractTest.test_readme_and_smoke_cover_done_and_report`:

```python
        m = re.search(r"(?ms)^### `done` — .*?\n(.*?)(?=^### |\Z)", readme)
        self.assertIsNotNone(m, "README must have a '### `done`' section")
        self.assertIn("one at a time", m.group(1))
        self.assertIn("Read-only until you confirm", m.group(1))
        self.assertNotIn("Strictly read-only", m.group(1))
        self.assertRegex(item20, r"(?i)one question per message")
        self.assertRegex(item20, r"(?i)until you confirm")
```

- [ ] **Step 8: Run it and watch it fail**

Run: `python3 -m unittest tests.unit.test_plugin.DocsAgyContractTest.test_readme_and_smoke_cover_done_and_report -v`
Expected: FAIL on `one at a time`

- [ ] **Step 9: Update `README.md` and `tests/SMOKE.md`**

- README, section `done`: after the first paragraph, describe the walkthrough (questions one at a time, variants with pros and cons and one recommendation, «стоп» and «остальное по рекомендациям», the summary and its confirmation). Replace the "Strictly read-only" bullet with "**Read-only until you confirm:**": then the skill applies the decisions, commits them in `commits` scope without pushing, and leaves them uncommitted in `worktree` scope.
- SMOKE, item 20: open questions come one question per message; `git status` and `HEAD` stay unchanged until you confirm the summary; after «да» only the decided changes are made.

- [ ] **Step 10: Run the whole suite**

Run: `tests/run.sh`
Expected: exit code 0

- [ ] **Step 11: Commit**

```bash
git add README.md tests/SMOKE.md tests/unit/test_plugin.py
git commit -m "docs: describe the question walkthrough of /herdr-review:done"
```
