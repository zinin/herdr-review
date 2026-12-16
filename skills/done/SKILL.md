---
name: done
description: Audit a finished herdr-review code review or delegated plan execution against this session's context and actual git/workspace changes, report discrepancies, walk through open questions one at a time, and close its remaining herdr tabs. Use when the user invokes /herdr-review:done, says «ревью закончилось», «делегирование закончилось», «проверь итоги и закрой вкладки», «проверь итоги ревью и закрой вкладки», «посмотри что сделал оркестратор», or «посмотри что сделал делегат». For a plain request to only close tabs without auditing results (e.g. «Закрой вкладки ревью» or «Закрой вкладку делегата»), use herdr-review close (see the review skill or delegate skill), not this skill. Requires HERDR_ENV=1.
---

# herdr-review: audit a finished review or delegation and close its tabs

You are the calling session where the task or plan was designed. You hold the full task context (goals, settled decisions, architecture, non-goals, scope boundaries) that the review orchestrator or delegated worker did not see directly. Your job is a read-only audit plus safe tab cleanup, then the user's decisions: resolve the finished `review` or `delegate` run via `<runner> report`, load the kind-specific audit protocol from `<skill_dir>/references/`, inspect artifacts and actual git/workspace changes against this session's context, close the finished run's herdr tabs safely (unless asked not to or unsafe), report your findings in Russian, walk through the open questions one at a time (step 5), and apply what the user decided (step 6). The repository stays untouched until the user confirms the summary (step 6).

## 1. Preconditions

```bash
test "${HERDR_ENV:-}" = 1 && echo inside-herdr
```

Nothing printed → «сессия не внутри herdr — запустите её в панели herdr», stop.

Find `<skill_dir>` (the real directory of this skill's `SKILL.md`, as given in Antigravity's "Available skills" list or the skill base directory in Claude Code) and find the runner `<runner>` as a literal absolute path: `<plugin_root>/bin/herdr-review`, two levels up from `<skill_dir>`. Always resolve `<runner>` with one standalone `realpath "<skill_dir>/../../bin/herdr-review"` call: it also follows a symlinked skill directory (such as under `~/.agents/skills/`), which the path itself does not reveal. (When `<skill_dir>` itself may be a symlink, keep `<skill_dir>` or resolve it via standalone `realpath "<skill_dir>"` so you can read `<skill_dir>/references/review.md` or `<skill_dir>/references/delegate.md` in step 4.) If that runner file does not exist, resolve `command -v herdr-review`. Neither exists → say so and stop. Substitute that literal `<runner>` path directly into every command below without quotes (quote it only if the path contains spaces or shell metacharacters) — never rely on a shell variable persisting across tool calls.

When `BypassSandbox` is available on the shell tool (Antigravity's terminal sandbox), pass `BypassSandbox: true` from the first call for checking or resolving `<runner>` (`test`, `realpath`, `command -v`) as well as every `<runner>` command (and `git -C "<repo>"` if `<repo>` is outside the current workspace) — never treat a sandboxed check failure as a missing runner — and run each command directly without `$(...)`, backticks, redirections, or quotes around `<runner>` (unless it contains spaces or shell metacharacters) so `agy` prefix permission rules apply. Never invoke `herdr` directly and never read files inside `~/.local/state/herdr-review/runs/...` directly with file tools.

## 2. Arguments

Recognise, in any order:

- `review`, or a review-specific Russian trigger («ревью закончилось», «проверь итоги ревью», «посмотри что сделал оркестратор») → explicit `--kind review`.
- `delegate`, or a delegate-specific Russian trigger («делегирование закончилось», «проверь итоги делегирования», «посмотри что сделал делегат») → explicit `--kind delegate`.
- An explicit run directory path → pass `--run "<dir>"` in step 3.
- `no-close`, `keep-open`, or Russian «не закрывай вкладки» → skip `close` and leave the tab(s) open.
- Any remaining free text → extra focus or question from the user to emphasize in the audit.

## 3. Fetch run metadata and resolve kind

Resolve the target run in strict priority order:

1. **Explicit `<dir>` given in step 2:** run:

```bash
<runner> report --run "<dir>" --json
```

   (also add `--kind review` or `--kind delegate` if an explicit kind was given alongside `<dir>`).

2. **Explicit kind (`review` or `delegate`, including kind-specific Russian phrasing) without `<dir>`:**
   - If this session itself launched an unaccepted/unclosed run of that kind earlier in this conversation and holds its exact `run_dir` (for example, a cross-repo delegation), fetch it directly:

```bash
<runner> report --run "<run_dir>" --kind <kind> --json
```

   - Otherwise query the latest run of that kind for this workspace:

```bash
<runner> report --kind <kind> --json
```

3. **Neither `<dir>` nor kind given:**
   - If this session itself launched a single `review` or `delegate` run earlier in this conversation that has not yet been accepted/closed here, pass its exact `run_dir` directly (`<runner> report --run "<run_dir>" --json`) — this handles cross-repo delegations seamlessly.
   - Otherwise query both `review` and `delegate` automatically:

```bash
<runner> report --kind any --json
```

Handle the response:

- Exit 1 → print stderr verbatim and stop («no review or delegate runs for this workspace» usually means you are standing in the wrong checkout).
- If JSON contains `"ambiguous": true` → both a `review` and a `delegate` run are unclosed for this workspace. Do **not** guess. Present `candidates` concisely in Russian (for each: `review` / `delegate`, `tab_title` или `run_id`, `phase`, время `finished_at` / `started_at`, `branch`, `commits_count`) and ask the user which run to audit (via the host's question tool if available, or plain text). After the user picks one, call:

```bash
<runner> report --run "<chosen_run_dir>" --json
```

- If `run_kind == "design-review"` → explain in Russian that `/herdr-review:done` audits `review` and `delegate` runs (`design-review` runs directly in the calling session and finishes itself), print `<runner> close --run "<run_dir>"` for plain tab closing, and stop without calling `close`.
- Lock onto the exact resolved `run_dir` from this JSON for every subsequent `<runner>` command — never `latest`.

## 4. Load the kind-specific audit protocol

Dispatch strictly by `run_kind` from the resolved JSON:

- `run_kind == "review"` → read `<skill_dir>/references/review.md` and execute its Phase Gate, Artifact & Git Audit, Close, and 3-Part Report steps (R1–R4), then continue to step 5 below.
- `run_kind == "delegate"` → read `<skill_dir>/references/delegate.md` and execute its Phase Gate, Report/Plan/Workspace Audit, Close, and 3-Part Report steps (D1–D4), then continue to step 5 below.
- Any other unexpected `run_kind` → report `run_id` and `run_kind` and stop without calling `close`.

**Read-failure guard:** If the selected `<skill_dir>/references/review.md` or `<skill_dir>/references/delegate.md` file cannot be read, report the error to the user and **stop immediately — do NOT call `close` and do NOT improvise the protocol from memory**.

## 5. Walk through open questions one at a time

Use the open-question criteria from the loaded reference file (one decision per question). Offer only variants step 6 can carry out: it never commits a file that holds the user's uncommitted work (or any live `git status` path), commits nothing in a `worktree`, non-git, or unborn-HEAD run, and never pushes.

Each message carries exactly one question: the audit reply (step R4 or D4) ends with question 1, and every later message holds the next one. Never put more than one question in a message. Write it as plain text, not through the host's question tool, and end your turn after it.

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

- The user understands the question without `report.md` or earlier messages: who acted or decided (AUTO, `autodecide`, the user in the orchestrator's tab, the fixer, or the delegated agent), what exactly, where (file, commit), and why this session doubts it. `(замечание #<n>)` is only for an item of `issues.md` in a `review` run; omit it for `delegate` runs and other items.
- At least two real variants (leaving it as is counts), each with pros and cons; recommend exactly one.

Answers:

- A variant letter or a variant of the user's own → record it and ask the next question.
- A variant of the user's own that step 6 cannot carry out (a push, committing in a `worktree`, non-git, or unborn-HEAD run, committing or discarding user uncommitted / live `git status` files, or destructive git reverts) → say so and agree on one it can before you record it.
- A bare «да», «ок» or «согласен» takes the recommended variant.
- A request for clarification → answer it; the same question stays open.
- «стоп» → the current and remaining questions stay undecided; go to step 6.
- «остальное по рекомендациям» (also «дальше сам», «решай сам», or the same in English) → the current and remaining questions take the recommended variant; go to step 6. Here these phrases end this walkthrough: do not invoke `/herdr-review:auto-decide`, which steers a running review.
- When a decision settles or changes a later question, say so and update N.

## 6. Sum up, confirm, apply

After the last question (or «стоп»), sum up in Russian under «Изменю:», «Оставляю как есть:» and «Не решено:» (only the non-empty groups), one line per item. Each line is understandable on its own, so that an item taken by recommendation can be vetoed.

Determine the commit mode before asking (read-only checks only):

- **Non-git `delegate` run (`is_git` is `false`):** skip git status/branch/commit steps completely.
- **Git `delegate` run (`run_kind == "delegate"` and `is_git` is `true`):** a `delegate` run always has `scope: null` in `report --json` — do **not** treat it as a legacy `null`-scope code review. Check whether `HEAD` exists via `git -C "<repo>" rev-parse --verify HEAD`:
  - If `HEAD` exists → it takes the `commits` commit branch below (run item 1's `status` command first and mark every «Изменю:» line that item 4 would leave uncommitted — a file of it holds the user's work, or it shares a file with such a decision — with «— останется незакоммиченным: <файл> с вашей работой»; item 1 runs `status` again after the yes).
  - If `HEAD` is still unborn (no commits exist in the repo yet) → never create the repository's initial root commit; leave changes uncommitted.
- **`review` run with `commits` or legacy `null` scope:** run item 1's `status` command first (it only reads) and end every «Изменю:» line that item 4 would leave uncommitted (a file of it holds the user's work, or it shares a file with such a decision) with «— останется незакоммиченным: <файл> с вашей работой»; item 1 runs it again after the yes.
- **`review` run with `worktree` scope:** commits nothing.

Nothing to change → say so and stop, without a confirmation question.

Otherwise close the summary with the matching confirmation question, in plain text, and end your turn:

- `commits` or a legacy `null` `review`, OR git `delegate` (`is_git` is `true` with valid `HEAD`) unless every «Изменю:» line is marked «останется незакоммиченным» → «Внести эти правки и закоммитить?»
- `worktree`, unborn-HEAD git `delegate`, or every «Изменю:» line marked «останется незакоммиченным» → «Внести эти правки без коммита?»
- Non-git `delegate` (`is_git` is `false`) → «Внести эти правки?»

Only a yes applies anything: an amendment updates the summary, a question gets an answer, and you ask again. «Нет» or «отмена» → apply nothing, say so and stop.

After the yes:

1. Before any edit:
   - If `is_git` is `false` (non-git `delegate`), skip git branch and status checks and proceed directly to item 2.
   - Otherwise (any `review` run, or git `delegate` with `is_git` `true`):
     - When `run_kind == "delegate"` and `head` is `null`, first check whether `HEAD` exists:

```bash
git -C "<repo>" rev-parse --verify HEAD
```

       - If `HEAD` is **still unborn**: verify the unborn branch name matches `branch` (when `branch` is non-null):

```bash
git -C "<repo>" symbolic-ref --short HEAD
```

         A branch other than `branch` → stop and say so. Then run the `status` command below to detect all paths holding user work, and leave changes uncommitted in item 4 (never create the repository's initial root commit).
       - If `HEAD` **now exists**: run `rev-parse --abbrev-ref HEAD` and `status` below. When `branch` is non-null and not `HEAD`, stop if the current branch differs from `branch`; if `branch` is `null` or `HEAD`, skip the ancestry check (since `head` is `null`) and warn if detached.
     - Otherwise (all `review` runs, and git `delegate` runs with non-null `head`), run:

```bash
git -C "<repo>" rev-parse --abbrev-ref HEAD
git -C "<repo>" -c core.quotePath=false status --short --untracked-files=normal
```

       A branch other than the run's `branch` → stop and say so. When `branch` is `HEAD` (a detached HEAD, with `<start_ref>` = `head` if non-null else `merge_base`), also stop unless `git -C "<repo>" merge-base --is-ancestor <start_ref> HEAD` succeeds.
     - Every path that `status` lists, and every one in `uncommitted_paths`, holds the user's work (an entry ending in `/` covers every path under it, and `old -> new` both paths).

2. Apply only what was decided, by editing files, and only under `<repo>` (not always the current directory). Undoing a fixer or delegate change undoes that change, not the whole commit that holds other changes. The only git writes of this step are item 4's `add` and `commit`: no `revert`, `checkout`, `restore`, `stash`, `reset`, `clean`, `switch` or `commit -a`, which can commit before the checks or destroy the user's work — **with one tightly-scoped exception** for restoring a file (e.g. under `docs/superpowers/`) deleted by a **commit** of a `delegate` run:
   - First verify the deleting `<commit>` belongs to the run's `commits` (match by hash prefix: `commits` stores abbreviated hashes, `%H` prints the full one) via:

```bash
git -C "<repo>" --literal-pathspecs log -1 --diff-filter=D --format=%H <head>..HEAD -- "<path>"
```

     (or `HEAD` instead of `<head>..HEAD` when `head` is `null` and `HEAD` exists).
   - Verify `<path>` does **not** currently exist on disk and does **not** appear in live `git status` (never touch a path present in live `git status` or `uncommitted_paths`).
   - Restore byte-for-byte into the working tree only. Keep `--literal-pathspecs` and the quotes: without them `[`, `*` or `?` in `<path>` also matches other files, and `restore` overwrites the user's uncommitted work there:

```bash
git -C "<repo>" --literal-pathspecs restore --worktree --source=<commit>^ -- "<path>"
```

     then stage and commit it through item 4's normal `add` + `<runner> exclusive -- commit` flow.

   In a file that holds the user's work (item 1), keep their changes: edit only the decided lines, and never delete, move, rename or rewrite the whole file; a decision that cannot be applied that way stays unapplied: say why.

3. Run the project's checks in `<repo>` through the build queue, so that they take turns with any review running on this machine:

```bash
<runner> exclusive -- sh -c 'cd "<repo>" && <command>'
```

   Give your shell tool's call a timeout that covers the command and up to 60 s of waiting for the turn, or run it in the tool's own background mode (never a shell `&`) and wait for it to end; checks that run longer than 30 minutes need `--timeout <seconds>` before the `--`. Exit code 75 with a `herdr-review exclusive: busy` line means it did not run: run the same call again later, never in a shell loop, and never run the command without the wrapper. If the checks fail, do not commit: show the output, name the files you changed (left uncommitted), and stop.

4. Unless `is_git` is `false`, `HEAD` is unborn, the scope is `worktree`, you asked «без коммита», or the user said not to, commit your own changes only. The commit takes its turn in the queue too, since its hooks may build or test (when `BypassSandbox` is available, pass it for `add` as well, since the sandbox keeps `.git` read-only; the checks and the commit are `<runner>` calls and take it anyway, as step 1 says):

```bash
git -C "<repo>" --literal-pathspecs add -- <paths>
<runner> exclusive -- git -C "<repo>" --literal-pathspecs commit -m "<message>" -- <paths>
```

   Inside the double quotes the shell runs a backticked word as a command and expands `$`: escape every backtick, `$`, `"` and `\` in `<message>` with a backslash. List the files in `<paths>` one by one, never a directory or `.`. A decision is committed whole or not at all: when any file it changes already held the user's work, commit none of its files and none of any decision that shares a file with it (repeat until nothing changes); leave them uncommitted and name them. Nothing left to commit → commit nothing. Exit code 75 on the commit means nothing was committed: run the same commit again later, never in a shell loop. If the wrapper itself fails (exit 1 with a `herdr-review exclusive:` line) or git rejects the commit (a hook, a signature), commit nothing: never bypass the wrapper or the hooks, show the output, name the files left staged but uncommitted, and stop. Never push.

5. Report what changed, the check results and the commit hash (when committed), or that nothing was committed and why. When a commit was made and anything stayed uncommitted, say that the checks ran on the whole working tree, uncommitted changes included, so they do not vouch for the commit alone.

**Hard rule:** never edit files, revert commits or commit before the user confirms the summary.
