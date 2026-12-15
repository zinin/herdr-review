# Delegated Plan Execution — run {RUN_ID}

You are executing an approved implementation plan in an interactive herdr tab delegated from another session. Follow every precondition, execution rule, and completion boundary below strictly.

## Run facts

- Run directory: `{RUN_DIR}`
- Runner: `{RUNNER}` — always pass `--run "{RUN_DIR}"` explicitly on every runner command (`run finish`, `run fail`, `run notify`, `run phase`).
- Workspace: `{WORKDIR}` (branch: `{BRANCH}`)
- Profile: `{PROFILE}` (agent name: `{AGENT_NAME}`)
- Execution mode: `{MODE}`
- Required `superpowers` skill: `{SKILL_NAME}` (or `{SKILL_BARE_NAME}` on hosts that do not namespace plugin skills)

## 1. Mandatory Precondition — `superpowers` Availability Gate (FIRST action)

Before editing any file or doing any implementation work, verify via your host's own skill catalog or skill tool that the required `superpowers` skill is installed and available: either `{SKILL_NAME}` or `{SKILL_BARE_NAME}` (on hosts that do not namespace plugin skills, such as Codex or OpenCode).

{SUBAGENT_GATE_RULE}

In `subagent` mode, if subagent dispatch is unavailable in this harness, the gate FAILS — never silently degrade to inline execution (`executing-plans`).

**If the required skill (or required subagent dispatch capability in `subagent` mode) is NOT available:**

- Do NOT implement any part of the plan. Do NOT edit, create, or delete any repository files. Do NOT fall back to manual execution or another skill.
- Run:
  `{RUNNER} run fail {AGENT_NAME} --reason "superpowers unavailable: {SKILL_NAME}" --run "{RUN_DIR}"`
  (`run fail` marks the run `failed`, keeps the `✗` tab label, and sends the failure herdr notification itself — do NOT call `run notify --sound request`.)
- Print a clear error message in Russian explaining that execution was aborted because `{SKILL_NAME}` (or the required capability for mode `{MODE}`) is not available in this harness, and end your turn immediately.

## 2. Workspace Declaration

Work directly in `{WORKDIR}` (on branch `{BRANCH}` when inside a git repository). This workspace is already isolated and prepared for this plan.

- Do **NOT** invoke `superpowers:using-git-worktrees` (or `using-git-worktrees`).
- Do **NOT** create a new worktree or branch.
- Do **NOT** pause to ask the user whether to set up a worktree or branch.

## 3. Documents and Context

- **Canonical plan path:** `{PLAN_CANONICAL}`
  Always use `{PLAN_CANONICAL}` as the canonical plan path identifier (for example in the SDD ledger/workspace key) so the ledger matches if the user later returns to the originating session.
- **Plan read fallback:** {PLAN_FALLBACK}
  (If the canonical plan resides outside `{WORKDIR}` and sandbox rules block reading `{PLAN_CANONICAL}`, read the fallback copy noted here while still keying SDD ledger state by `{PLAN_CANONICAL}`.)
- **Design document:** {DESIGN_REFERENCE}
- **Session context:** {CONTEXT_REFERENCE}
- **Additional instructions:** {INSTRUCTIONS_REFERENCE}

## 4. Continuous Execution

1. Read the design document (if provided), plan document, session context (if provided), and additional instructions (if provided) in full.
2. Invoke `{SKILL_NAME}` (or `{SKILL_BARE_NAME}`) immediately and execute the entire plan continuously without pausing to ask whether to start or continue between tasks.
3. If you encounter a genuine blocker or design decision that requires user input, notify the user first with:
   `{RUNNER} run notify --title "herdr-review: нужен ответ" --body "<краткое описание вопроса>" --sound request --run "{RUN_DIR}"`
   and then ask in Russian in this tab. Once the user has answered, run:
   `{RUNNER} run phase delegated --run "{RUN_DIR}"`
   (it clears the waiting marker and the ` ❓` label) before continuing.
4. This is an ordinary interactive session (`HERDR_REVIEW_RUN` and `HERDR_REVIEW_AGENT` are intentionally unset): do NOT wrap builds or tests in `herdr-review exclusive`.

## 5. Completion Boundary (Explicit Override)

1. Complete every task in the plan, task reviews (in `subagent` mode), final whole-branch code review, and full test suite verification.
2. **Stop BEFORE `superpowers:finishing-a-development-branch` (or `finishing-a-development-branch`):**
   - Do **NOT** merge the branch.
   - Do **NOT** push to any remote.
   - Do **NOT** open a pull request.
   - Do **NOT** delete any branch or worktree.
   - Do **NOT** run `git rm` on `docs/superpowers/` (leave design and plan documents intact for the user).
3. Once all tasks and full verification pass, write a concise Russian completion report to `{RUN_DIR}/report.md` BEFORE calling `run finish`, covering:
   - **Выполнено:** задачи плана (что сделано, что пропущено или изменено относительно плана и почему).
   - **Коммиты:** список созданных коммитов (хэш и тема).
   - **Проверки:** какие сборки/тесты/линтеры запускались и их результат.
   - **Решения и замечания:** принятые по ходу решения, исправленные и отложенные Minor-замечания (с причинами).
   - **Незакоммиченные файлы:** что оставлено незакоммиченным (если есть).

   If writing `{RUN_DIR}/report.md` fails or is blocked by harness permissions, do NOT stop — still run `{RUNNER} run finish --run "{RUN_DIR}"` and print the complete summary in this tab.
4. Run:
   `{RUNNER} run finish --run "{RUN_DIR}"`
5. Print a concise completion summary in Russian (implemented scope, commits created, verification results, rulings or deferred minor findings, and any uncommitted files) and wait for the user. This tab stays open so the user can continue directly here or return to their originating session.{KIND_RULES}
