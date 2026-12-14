# `/herdr-review:done`: walk through open questions one at a time

2026-12-14. A small change.

## Intent

Today `done` ends its audit with one short list of questions: step 7, item 3 of
`skills/done/SKILL.md` asks for exactly that. The user often cannot tell what a question is
about and has to answer all of them at once. Instead: one question per message, explained in
full, with options, their pros and cons, and one recommendation.

## Goals, non-goals, anti-goals

- **Goals:** one open question per message, understandable without `report.md` or earlier
  messages; nothing in the repository changes before the user confirms the final summary.
- **Non-goals:** the disputed loops of the orchestrator and of `design-review`; runner or CLI
  changes; the audit itself (steps 1–6); saving decisions to disk.
- **Anti-goals:** two questions in one message; a question that needs `report.md` to be
  understood; an edit before the confirmation.

## Constraints

- One `SKILL.md` for several hosts: questions are plain text, not a host question tool.
- The skill body stays under `AGY_SKILL_MAX_BYTES` (24,000; it is 14,722 now).
- `CHANGELOG.md` and versions change only in release commits, so not here.

## Approaches

1. **Skill instructions only (chosen).** Decisions live in the session's context; every
   question repeats the decisions made so far.
2. Also save decisions through a new runner command. Survives `/clear` and compaction, but
   adds code and tests and makes `done` write into the run directory. Rejected: a walkthrough
   normally ends in one sitting.
3. The host's question dialog. Rejected: the explanation does not fit in it.

When to apply decisions: **after the last question, with one confirmation (chosen)**, or
after each answer (rejected: pauses between questions, and `done` stops being an audit at the
first answer).

## Design

### Report (step 7)

Sections 1 and 2 stay, but whatever needs the user's decision is left out of them: there is no
brief list of questions anywhere. Section 3 gives the number of questions and the first one,
in the same message. No questions → say so, as today.

### What becomes a question

The same criterion as today: anything worth confirming, reverting or redoing. One decision
per question.

### A question

```
Вопрос i/N: <название> (замечание #n)

О чём речь: what was done or dismissed, by whom, where (file, commit), and why this
session doubts it.

Вариант A: …   Плюсы: …   Минусы: …
Вариант B: …   Плюсы: …   Минусы: …

Рекомендую X, потому что …

Уже решено: …
Ответьте буквой, своим вариантом, «стоп» или «остальное по рекомендациям».
```

- At least two real variants («оставить как есть» counts), each with pros and cons; exactly
  one recommendation.
- The turn ends after the question. The next one comes only after a decision.
- A request for clarification is answered, and the same question stays open.
- «стоп»: the current and remaining questions stay undecided; go to the summary.
- «остальное по рекомендациям» (also «дальше сам», «решай сам»): the current and remaining
  questions take the recommended variant.

### Summary and applying

- The summary lists what will change, what stays and what is undecided, one line each. A line
  is understandable on its own, so a decision taken by recommendation can be vetoed.
- Nothing to change → say so; no confirmation.
- The confirmation question names what happens in git, by the run's scope: `commits` (or a
  legacy `null`) → apply and commit; `worktree` → apply without a commit, as the fixer does.
  The user may amend any item first. Nothing is applied without their yes.
- After the yes, the session itself:
  1. checks that `<repo>` is still on the run's `branch`, otherwise stops and says so;
  2. applies only what was decided: undoing a fixer change undoes that change, not a whole
     commit that holds other fixes;
  3. runs the project's checks;
  4. commits only its own changes, never the user's uncommitted work (a file that already
     holds such work stays uncommitted), and does not push;
  5. reports what changed, the check results and the commit hash.

### Read-only rule

The intro and the hard rule change from "never edit during `done`" to "never edit, revert or
commit before the user confirms the summary".

### Tests and docs

- `test_done_skill_contract` in `tests/unit/test_plugin.py`: the new assertions first, failing.
- `README.md`, section `done` (the walkthrough, the "Strictly read-only" bullet).
- `tests/SMOKE.md`, item 20.

## Left to the builder

The exact wording, step numbering, the test regexes, the frontmatter description.
