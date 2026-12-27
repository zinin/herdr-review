# Changelog

All notable changes to herdr-review will be documented here.

## [0.12.1] - 2026-12-27

### Fixed
- **Antigravity CLI (`agy`) startup race, false `working` confirmations, and duplicate prompts** (`herdr_review/sensor.py`, `herdr_review/agy.py`, `herdr_review/session.py`, `herdr_review/pool.py`, `herdr_review/launch.py`, `herdr_review/delegate.py`, `herdr_review/status.py`, `herdr_review/cli.py`):
  - The statusLine sensor (`herdr_review/sensor.py`) now records `context_window` (`context_window.context_window_size`) and a monotonic `last_work_seq` carried across subsequent `idle` writes and preserved even when an older working snapshot arrives out of order.
  - Both single-tab launches (`launch`, `delegate`) and pool starts (`start-reviewers`, `start-fixer`) now wait via `agy.wait_for_state()` for `agy`'s sensor to report a settled TUI (`context_window > 0` and outside `authenticating`/`initializing`, up to 30 s initial / 10 s subsequent with a 10 s settle cap and 2 s `agent_get` liveness checks, falling back cleanly if the sensor file never appears) before `mcp_check()` and the initial prompt.
  - Prompt delivery verifies acceptance via `agy.confirm_prompt()` (15 s confirmation window after `herdr` ok, 10 s stall grace after `agent_prompt_stalled`/timeout, stale-snapshot filtering, `last_work_seq` recognition for turns that finish back to `idle` before polling, and `prior_active`/`min_work_seq` guards so an active prior turn finishing never falsely confirms a stalled prompt).
  - Refuses blind second prompts when `agy` already accepted, finished, entered a confirmation dialog or error state, lost its sensor state file, or changed screen materially; performs at most one safe in-place retry when `agy` stays truly idle on an unchanged screen (retrying baseline `agent_read` once and failing closed when unavailable).
  - Scopes `agy` login/trust screen refusal in `AgentPool._send_agent_prompt()` to pre-prompt / missing-sensor / `context_window == 0` states so mid-session quoted dialog text never causes false failures.
  - Tracks `prompt_confirmed` in `AgentPool` so a stalled fixer is not reported as delivered, preserves concurrent `run fail` decisions in `RunStatus._merged` and `AgentPool`, and preserves timeout exit codes (`rc=124`).
  - `DelegateWorkflow.prompt()` reloads status, refuses `phase == "finished"`, and revives `aborted`/`failed` runs back to `delegated` when a prompt is accepted (clearing `abort_reason`/`finished_at`/`waiting_for_user` and refreshing `latest-delegate`).
- Updated `tests/fake-herdr/herdr` (simulating `agy` sensor state with incrementing `seq`), `README.md`, `skills/delegate/SKILL.md`, `skills/review/SKILL.md`, and orchestrator/caller prompts (`prompts/orchestrator.md`, `prompts/supervise-reviewers.md`, `prompts/design-caller.md`).

## [0.12.0] - 2026-12-16

### Added
- **Semantic tab naming across `review`, `delegate`, and `design-review`** (`herdr_review/session.py`, `herdr_review/herdr.py`, `herdr_review/launch.py`, `herdr_review/delegate.py`, `herdr_review/design_review.py`, `herdr_review/pool.py`):
  - Compact tab labels show the model/profile name only when >1 model runs simultaneously: `dl: <title>` for `delegate` (no ` ⏳` while working), `rv <title>: orch` / `rv <title>: <profile>` / `rv <title>: fixer` for `review`, and `dr: <title>` (1 reviewer) vs `dr <title>: <profile>` (2+ reviewers) for `design-review`.
  - Explicit `--title` flag on `launch`, `delegate`, and `design-review`, plus automatic fallback derivation (from plan/design/draft filename, git branch, description, or workspace basename) and collision disambiguation (`<title>/<repo>`, then `<title> #2`, `#3`, …) against live herdr tabs (`herdr tab list`) and unclosed same-session runs.
  - Semantic titles are surfaced in desktop notifications, unfinished-run warnings, `status` (`title: <tab_title>`), and build-queue lines (`прогон <id> · <title>`).
- **Universal modular `/herdr-review:done` for both `review` and `delegate`** (`skills/done/SKILL.md`, `skills/done/references/review.md`, `skills/done/references/delegate.md`, `herdr_review/report.py`, `herdr_review/cli.py`, `prompts/delegate.md`):
  - `herdr-review report --kind any` auto-selects the sole unclosed `review` or `delegate` run, returns `{"ambiguous": true, "candidates": [...]}` when both are unclosed (and exits 1 listing both in text mode), and selects the newest closed run when none are unclosed, while bare `report`, `status`, and `close` remain `review`-only.
  - `report` exposes `caller_is_run_tab` (skipping `close` when invoked inside the run's own tab), `handoff`, and staged `docs/*` artifacts (`plan`, `design`, `context`, `instructions`) using `dir_fd` + `O_NOFOLLOW` hardening; `prompts/delegate.md` instructs workers to write `{RUN_DIR}/report.md` before `run finish`.
  - `skills/done/SKILL.md` stays under Antigravity's 24,000-byte limit by keeping dispatch and the shared one-by-one walkthrough/apply steps in `SKILL.md` and delegating kind-specific audit protocols to `references/review.md` and `references/delegate.md`, with `delegated`-idle confirmation, resumed/replacement-agent close guards (including `idle` replacement agents), and `--literal-pathspecs` restore safety.

### Changed
- **Tab and pane ownership verification** (`herdr_review/pool.py`, `herdr_review/session.py`, `herdr_review/runner.py`):
  - Records `tab_label` and `terminal_id` for tabs and panes, verifying both label and `herdr pane get` (`tab_id` and `terminal_id`) on `close` and every status relabel (`_rename_tab_if_ours` in `AgentPool`). Manually renamed tabs keep their user-given name even while a run is active, moved panes and multi-pane `grid` layouts are handled safely, and an unowned new `terminal_id` in a matching tab after a `herdr` restart is recognized as restored while a `terminal_id` recorded by another run stays protected (`left_open`). Legacy runs without `tab_label`/`terminal_id` fall back to `<prefix>-<run_id>:`.
  - `cmd_status` overlays read-only live agent state on unclosed `delegate` runs in both `delegated` and `finished` phases; `live_agent_view` verifies tab/pane ownership read-only before probing a replacement agent in the pane after `agent_not_found`, and returns `unknown` on transient `herdr` errors.
- Updated `README.md`, skill docs (`review`, `delegate`, `design-review`, `done`), and `tests/SMOKE.md` (items 21–22).

### Upgrade notes
- **Multi-host upgrade warning:** if `herdr-review` is installed in multiple hosts on the same machine (Claude Code, `agy`, Grok, Codex, OpenCode, or a shell checkout linked into `~/.local/bin/herdr-review`), update all installations together. An older `close` only recognizes `<prefix>-<run_id>:` labels and would treat new semantic tab labels as foreign, leaving tabs open while still recording `closed_at`.

## [0.11.0] - 2026-12-14

### Changed
- `/herdr-review:done` (`skills/done/SKILL.md`) raises its open questions one per message instead of ending the audit with
  a short list of them, and applies the user's decisions after one confirmation. Until then it changes nothing in the
  repository.
  - The audit ends with the number of questions and the first one. Uncommitted and `skipped` fixes that ask nothing are
    reported as notes.
  - Each question says what it is about, gives at least two variants with their pros and cons and recommends one.
    «стоп» leaves the rest undecided, «остальное по рекомендациям» takes the recommendations.
  - The summary marks what would stay uncommitted and names what happens in git: a commit after a review of commits,
    none after a `worktree` review or when nothing can be committed.
  - Applying edits only the run's repository, keeps the user's lines in a file that holds their uncommitted work and runs
    no git command that discards work. A decision is committed whole or not at all, with `--literal-pathspecs`. The
    project's checks and the commit take their turn in the build queue (`herdr-review exclusive`), a failed commit is not
    worked around, and nothing is pushed.
- README and smoke checklist item 20 describe the walkthrough and its safety rules.

## [0.10.0] - 2026-12-07

### Added
- `/herdr-review:done` Agent Skill (`skills/done/SKILL.md`, cross-linked from `skills/review/SKILL.md`) for post-review
  audit and safe tab cleanup from the calling session: reads a finished code review's artifacts via `herdr-review report`,
  audits actual read-only `git -C` diffs (`commits`, `worktree`, legacy `scope: null`, and staged `applied, not committed`
  fixes via `diff HEAD`), cross-checks commit hashes against `fix-reports` before attributing commits to the fixer (listing
  other mid-run and post-run commits separately), compares orchestrator/fixer decisions against this session's context
  (or `description` + `plan` after `/clear`/compaction), closes tabs by exact resolved `run_dir` (`close --run "<run_dir>" --json`)
  only when `phase == "finished"` (skipping when `no-close`/`keep-open` or already-set `closed_at`), and stays strictly
  read-only on the repository.
- Read-only `herdr-review report` CLI subcommand (`herdr_review/report.py`, `herdr_review/cli.py`) with exact
  run-resolution parity with `status`/`close` (`--kind` defaulting to `None`, no `HERDR_ENV=1` or `herdr` dependency):
  - `--json` returns compact metadata + an `artifacts` index (byte/line counts, reviewer `state`/`result_ok`/`collected`,
    `decisions_expected` matched by the prompt's `**Decision log (` heading, and `uncommitted_paths` via
    `gitutil.status_paths`) while stripping internal `codex_pane_baseline` / `codex_pane_baseline_generation` and
    non-public `run.json` fields.
  - Selective retrieval via `--artifact report|issues|decisions|plan|fix-reports|fix-report:<id>|fix-tasks|fix-task:<id>`
    (with `fix-tasks` stripping boilerplate after `## Files changed during the review`) and repeatable `--review <profile>`.
  - Hardened artifact reads using step-by-step `dir_fd` traversal (`O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC`), `fstat`
    regular-file verification (skipping symlinks, FIFOs, Unix sockets, and directories), and 1 MiB UTF-8-boundary-safe
    truncation.
- Phase 5 decision persistence in `prompts/orchestrator.md`: appends each disputed issue's analysis
  (`## [Спорное i/D] #N <title>` through `### Рекомендация` and `### Проверка решения`) to `{RUN_DIR}/decisions.md`
  before waiting or applying (preserving prior entries), then appends `### Итог` linking `fix-<n>-report.md` (plus
  deferral/unsettled stubs on «стоп» and Phase 4 / mid-Phase 5 fixer failures).

### Fixed
- `AgentPool.close()` (`herdr_review/pool.py`) now records `closed_at` only when no tab failed to close (reverting
  `closed_at` if closing the caller's own tab fails), so a failed `close` attempt is never mistaken for completed tab
  cleanup on retry.

## [0.9.1] - 2026-12-05

### Fixed
- **Antigravity CLI (`agy`) login screen refusal and startup guards:** `herdr_review/dialogs.py` now recognizes and
  refuses both `agy` not-signed-in screens (login-method selector and OAuth authorization-code prompt, including
  narrow-pane wraps, clipped headers, and ANSI escapes) before any prompt is sent, across single-tab launches
  (`launch`, `delegate`) and pool starts (`start-reviewers`, `start-fixer`). Startup dialog detection and Codex
  startup-update flags are now scoped by optional `kind`, and `start_single_tab_agent()` refuses a blind second prompt
  after a stall when the screen changed materially (warning that the agent may already be working on the first prompt
  or showing an unknown dialog, while still allowing retries on healthy 1–2 line status/mode updates such as `agy`'s
  async `> Auto mode` / `• auto`).
- **`agy` orchestrator and delegate permission prompts:** quoting the runner executable disables `agy`'s `command(...)`
  prefix matching. Prompts (all 11 templates), skills (all 4 `skills/*/SKILL.md`), and CLI hints now format the runner
  path via `runner_cmd()` (`shlex.quote`, plus `dquote_escape()` inside double-quoted `herdr agent prompt "..."`),
  emitting shell-safe paths unquoted while safely quoting paths with spaces or metacharacters. `herdr_review/agy.py`
  drops dead quoted `command("<runner>" ...)` rules and emits unquoted prefix rules only when the runner path is a
  single shell-safe prefix word (rejecting spaces, metacharacters, and `regex:` prefixes).
- **`collected` reviewers hijacking the build queue:** `herdr-review exclusive` now refuses agents in state `collected`
  (both immediately and when a waiting wrapper's turn arrives after collection), and `AgentPool` stops any live queue
  holder when `collect_reviewers()` transitions a reviewer to `collected` or `failed` or when `_apply_prompt_result()`
  marks an agent `failed`.

## [0.9.0] - 2026-12-03

### Added
- `/herdr-review:design-review` skill and `herdr-review design-review` CLI workflow for multi-agent read-only review of
  design docs, implementation plans, design+plan pairs, or unwritten in-chat drafts in parallel herdr tabs
  (`dr-<id>: <profile>`), returning findings directly to the calling session for deduplication, codebase verification,
  direct fixes on original files (without auto-commit), dismissals with justification, one-by-one disputed triage, and
  optional `autodecide` (including switching mid-flow or via `/herdr-review:auto-decide`). Works in git repositories,
  unborn-HEAD git repositories (tracking drift via the empty tree), non-git directories (refusing `$HOME`, `/`, their
  ancestors, and system roots), and with files outside the workspace.
- `/herdr-review:delegate` skill and `herdr-review delegate` CLI workflow for fire-and-forget handoff of a finished
  design and plan to another harness tab (`dl-<id>: <profile>`) using explicit `superpowers` execution mode
  (`subagent` → `superpowers:subagent-driven-development`, `native` → `superpowers:executing-plans`). Runs in a clean
  interactive environment (omitting `HERDR_REVIEW_RUN`, `HERDR_REVIEW_AGENT`, and `GIT_OPTIONAL_LOCKS`), enforces a
  strict fail-fast gate when `superpowers` (or subagent dispatch in `subagent` mode) is unavailable, preserves the
  canonical plan path for SDD ledger identity (with a staged read fallback for external plans), skips worktree prompts,
  stops before `finishing-a-development-branch`, never auto-closes the delegated tab on `finish`, supports read-only
  live `status` overlays, and refuses implicit `close` unless targeted by path or `--kind delegate`.
- Shared agent-lifecycle core (`herdr_review/session.py` + `AgentPool` in `herdr_review/pool.py`) with `RunKindSpec`,
  atomic `latest` / `latest-design-review` / `latest-delegate` symlinks (`latest` stays review-only), CAS phase
  transitions under `status.lock`, Codex startup-update guard on single-tab launches, interactive OpenCode mode and
  `agy.delegate_rules()` allowlists for delegated sessions, and a shared `prompts/supervise-reviewers.md` supervision
  fragment rendered into both `orchestrator.md` and `design-caller.md`.
- CLI flags and subcommands: `--kind review|design-review|delegate` on `status` and `close`, `--checkin SEC` on
  `run wait`, `run reviews`, `run caller`, and `--report-file PATH` on `design-review`'s `run finish`.

### Changed
- `/herdr-review:auto-decide` targets `--kind review` when invoked standalone (so intervening `design-review` or
  `delegate` runs do not hide an active code review) and flips an active in-session `design-review` disputed loop when
  invoked there.
- `.antigravity-plugin/plugin.json` updates `suggestedPrompts` (within the 3-item cap) to `/herdr-review:review default`,
  `/herdr-review:design-review`, and `/herdr-review:delegate`, and keeps description/version parity with
  `.claude-plugin/plugin.json` and `herdr_review/__init__.py`.

## [0.8.0] - 2026-11-30

### Added
- Antigravity CLI (`agy`) as a plugin host: a native `.antigravity-plugin/plugin.json` manifest, installation with
  `agy plugin install`, and both skills running from `agy` inside herdr — they ask through `ask_question`, request
  `BypassSandbox: true` in agy's terminal sandbox and wait for a command that agy moves to the background.

### Changed
- The skills substitute the runner's literal path into every command instead of a `$HR` shell variable, which does
  not survive between shell tool calls; `auto-decide` runs `status --json` without `--run`, so the CLI picks
  `HERDR_REVIEW_RUN` or the repository's latest run itself.
- With a single profile in `profiles --json`, the `review` skill skips questions 1–3, assigns that profile to all
  three roles, and asks only about `autodecide`.

## [0.7.0] - 2026-11-30

### Added
- Agents of kind `agy` (Antigravity CLI) as reviewers, orchestrator and fixer. Each starts with session-only settings
  that trust the repository and set herdr-review's sensor as its status line (`herdr-review sensor`), which keeps
  agy's state in `<run_dir>/agy/` and shows the user's own status line; the run directory is added with `--add-dir`.
  The runner marks an agy agent `blocked` while it waits for a confirmation, which herdr does not always see, and
  keeps it `working` while its background tasks or subagents run. agy's trust dialog is refused, never answered.
  The prompts send herdr, runner and git commands outside agy's sandbox and tell agy agents to read `CLAUDE.md`; the
  orchestrator knows agy's dialogs. `launch`, `run prompt`, `collect` and `auto-decide` never type into an agy dialog
  while the sensor's state is readable; without it the runner goes by herdr's status, as for other kinds.
  The orchestrator's session also allows its own `herdr agent read`, `send-keys` and `prompt` commands and the
  runner's `run` and `status` (never `exclusive`), which auto mode would otherwise ask about with nobody to answer.

## [0.6.1] - 2026-11-18

### Fixed
- A claude agent starts again under Claude Code 2.1.326 and later. That release asks at startup whether to trust a
  directory passed with `--add-dir` that it has not trusted before, and the example config's claude profiles passed
  one for the runs directory: every claude agent stopped at that dialog, and a launch failed with `agent_not_ready`.
  herdr-review now grants the runs directory in the session `--settings` it gives every claude agent
  (`permissions.additionalDirectories`), which Claude Code takes without the dialog, and leaves a claude profile's
  `--add-dir` for the runs directory, or for a directory inside it, out of the agent's command line; `runner.log`
  names the flag it left out. A profile with its own `--settings` keeps its arguments as they are.
- The runner recognizes that dialog and never answers it, as it never answers the MCP approval dialog: a yes trusts
  the directory, which only the user may decide. An agent stopped at it leaves the run with a reason that says what
  to change in its profile.

### Changed
- The example config's claude profiles pass no `--add-dir`; codex keeps its own.

## [0.6.0] - 2026-10-10

### Fixed
- A reviewer or the fixer that herdr reports idle, done or unknown while it waits for its own background work stays
  `working`: its command in the build queue, for every agent kind, and for grok any background task or subagent that
  grok's status line shows above its input (trusted alone for 30 minutes at most). `collect` looks at such a reviewer
  again before it takes its review, re-prompts it or fails it, so a reviewer waiting for its own tests is neither
  collected on a draft, nor re-prompted, nor failed.
- The wrapper runs nothing for an agent whose CLI exited (`gone`), nor once its review is over (`finished`,
  `aborted`), like for an agent `run fail` took off, also when that happens just as it takes its turn: a background
  wrapper still waiting for its turn no longer starts a build after the review, in a `scratch/` already removed.
- An agent whose CLI exited (`gone`) no longer leaves its command holding the build queue up to its `--timeout`:
  the runner stops it, as `run fail` does. A `close --force` that leaves a tab open, and with it the run in
  progress, makes the agents whose tabs did close `gone` too.
- `close --force` stops once more, after it has set the run `aborted`, a wrapper of the run that took the build
  queue while the tabs closed, and reports that stop apart from the first one (`exclusive_stopped_while_closing`).

### Added
- `herdr-review exclusive` registers each wrapper of a review in `<run_dir>/wrappers/<pid>-<token>.json` while it
  waits for its turn and while it runs its command, and keeps that entry live by holding a lock on
  `<pid>-<token>.lock`, so it works for an agent whose CLI runs its commands in a PID namespace of their own, such as
  Codex.
- `background`: what an agent that herdr shows idle still waits for, in `run wait`, `run prompt`, `start-reviewers`,
  `start-fixer`, `status.json` and `herdr-review status` («фон:»).

### Changed
- The heavy-command rules let an agent start the wrapper through its shell tool's own background mode, never with a
  shell `&`, and ask it to wait for every command it started before it replies DONE. The orchestrator leaves an
  agent with `background` alone and never presses a key in a grok tab that shows a running background task or a
  queued prompt, except to answer a `blocked` dialog.

## [0.5.0] - 2026-10-04

### Added
- One automatic restart per reviewer of kind `codex` and run after a successful startup update followed by a
  confirmed process exit. The replacement keeps the original pane, working directory, environment, arguments
  and review prompt. `update_restarts` records the persistent one-shot budget separately from prompt retries.
- A persisted, launch-specific 600-second deadline for running startup installers. `wait` and `collect` keep
  them pending without sending extra input; an expired, still-live, non-blocked installer becomes `failed`
  with its masked diagnostic screen. Genuine permission dialogs retain their existing handling.
- Launch-generation fencing and a per-reviewer guard across restart claims, replacement startup and every Codex
  prompt submission. Concurrent commands defer while another runner owns startup or input, reporting
  `codex_restart_pending: true`; `run fail` stays available for explicit removal.

### Changed
- Update provenance compares masked baselines and evidence from up to 10,000 available `recent-unwrapped` pane
  history rows, independently of the 40-row `last_screen` diagnostics. Exact prefix or unique retained-tail
  alignment is required; unavailable, wrong-generation, discarded or ambiguous history follows ordinary failure
  handling. Confirmed sessions and manual revival close startup recovery; a second update exit gets no restart.
- Codex prompt delivery revalidates its original generation, current lifecycle and retry quota inside the shared
  startup guard. Deferred or superseded commands send no input and consume no retry quota.

### Fixed
- Overlapping status saves retain current lifecycle state, successful prompt delivery, owned retry increments,
  collect quotas and the spent restart budget.
- Delayed Herdr responses are re-read after concurrent startup progress, keeping an active reviewer pending.
- Accepted failures survive restart claims, startup, state writes and automatic prompt completion. A rejected
  `run fail` reports a conflict before stopping a replacement's queue holder. Explicit terminal revival through
  `run prompt` preserves diagnostics until its result.
- Observers cannot mark the newly claimed generation `gone` before its replacement has started, or submit an
  extra first review prompt. Startup guards release on completion, errors or process exit; abandoned claims
  keep their spent restart budget and resume ordinary failure handling.
- Successful updates with verbose installer output are recognized while old success messages remain excluded
  from the current launch's evidence.

## [0.4.0] - 2026-09-28

### Added
- Agents of kind `opencode` (OpenCode 2). herdr-review starts each with `--standalone`, a private OpenCode server
  that gets the agent's environment, with `OPENCODE_CONFIG` naming `<run_dir>/opencode.json`, a session-only config
  that allows the run directory and denies the question tool and reading `.env` files other than `.env.example`,
  and with `OPENCODE_DISABLE_PROJECT_CONFIG=1`, so the repository's own OpenCode config, which could override those
  rules, and its root `AGENTS.md` stay out; a profile may set it to `0`. The profile names its model in
  `OPENCODE_CONFIG_CONTENT`. The validator requires that value, in a profile of any kind, to be a strict JSON
  object: comments, trailing commas, `NaN`, `Infinity` and an empty value are refused.

### Changed
- A `--plan` file outside the repository is copied into `<run_dir>/plan/`, and the prompts name the copy: every
  agent may read it there, while elsewhere an agent may have to ask and an opencode orchestrator has nobody to answer.
- The orchestrator answers OpenCode's permission dialog with `Allow once` or `esc`, never `Always allow`, dismisses
  its question form before it answers, interrupts a stuck OpenCode agent with two `esc`, and takes an agent with a
  red `Error: …` line off the run.
- The heavy-command rules and `run wait` tell an agent whose shell tool stops a call after a timeout of its own to
  give the call a longer one.

### Fixed
- A profile's `${VAR}` expands to its launch value for the reviewers and the fixer of every kind, even when the
  orchestrator's tab sets that variable to a value of its own: its profile's `env`, or an opencode orchestrator's
  `OPENCODE_CONFIG`.

## [0.3.0] - 2026-09-26

### Added
- `herdr-review exclusive -- <command>`: runs a heavy command — a build, tests, a dependency install, a server — only
  while it holds the machine's build queue (`<runs_dir>/exclusive.lock`), one at a time among every review on the
  machine. It waits up to 60 s for its turn (`--wait`) and exits 75 without running the command when the turn does
  not come; a command still running after 30 minutes (`--timeout`) is stopped, with every process under it, and the
  wrapper exits 124. The reviewer and fixer prompts require it for every heavy command, the fixer's commits included,
  since a commit's hooks may build or test; the orchestrator refuses a heavy command run without it when an agent's
  CLI asks.
- `herdr-review status` names who holds the build queue (`exclusive` in `--json`).

### Changed
- `run fail` stops the failed agent's command that still holds the build queue, and the wrapper runs nothing more for
  that agent; `run finish` and `close` stop any command of their run that still holds it.
- Every agent starts with `HERDR_REVIEW_AGENT` naming it, and with `GIT_OPTIONAL_LOCKS=0`, so its `git status` no
  longer takes `.git/index.lock` from under the owner's `git commit`. The runner's own check of the working tree no
  longer takes it either: it compared the tree with `git diff`, which rewrites the index after a change to a file's
  stat alone.
- `run.json` records `runs_dir`.

## [0.2.0] - 2026-09-24

### Added
- `settings.scope`, `launch --scope` and the skill argument `scope=`: the change under review is the
  branch's commits (`git diff <merge-base> HEAD`), or the working tree when nothing is committed. The
  owner's uncommitted edits and untracked files stay out of a review of the commits and are listed in
  `<run_dir>/uncommitted.txt`; the launch summary says so. In the working-tree scope the reviewers get
  the untracked files as a list, with binary and large ones marked to skip, and the fixer commits
  nothing: every fix it applies is left for the owner to commit, as the launch summary says, and a fix
  that would delete, move or rename one of the owner's uncommitted files is still skipped.
- `herdr-review close`: closes every tab and pane of a finished run; `--force` for one in progress.
  It runs only from the herdr session the run was launched in, and leaves open a tab whose ID now
  names another tab, listed as left open (`left_open` in `--json`) rather than as closed.
- A scratch directory per reviewer, `<run_dir>/scratch/<profile>/`, for its experiments; `run finish`
  deletes it.
- The runner answers the trust dialogs of Codex and Grok, as it answers Claude Code's.

### Changed
- Claude Code's MCP approval dialog is never answered: every answer, Esc included, is saved into the
  repository's `.claude/settings.local.json`. Profiles of kind `claude` start with
  `--settings '{"enableAllProjectMcpServers": true, "attribution": {"commit": ""}}'` unless they pass
  their own `--settings`, so the dialog does not appear and the agents get every MCP server; an agent
  that still stops at it leaves the run with the reason, also where a narrow pane of the grid layout
  wraps the dialog's text. The empty `attribution.commit` keeps Claude Code's trailer out of fix
  commits.
- The fixer never deletes, moves, renames or commits the owner's uncommitted files; a fix inside one
  is applied and left uncommitted. In a review of the commits, the orchestrator dismisses findings
  about the owner's uncommitted files outside the change.
- Fix commits follow the repository's own commit style instead of fixed `review:` subjects; the
  orchestrator verifies each one by hash and subject.
- `run finish`, `status` and the report list the commits made during the run, not every commit since
  the merge-base. A merge commit that brings the base in during the run is listed alone, without the
  base's commits; a fast-forward to the base still lists them. When the branch was rewritten during
  the run (a rebase, an amend, a reset or a branch switch), git can no longer tell which commits are
  the run's, and they list the fixer's commits as the orchestrator noted them from its reports.
- Drift is worded as a change of the working tree, not as a reviewer's doing: `status` says «рабочее
  дерево изменилось во время ревью», and `drift_status` holds only the `git status --short` lines
  that are new since the launch, so the owner's files uncommitted then are not reported as changed.
  A line of the launch whose path no line shows any more is listed as `gone since launch: …`:
  uncommitted work reverted, stashed or committed during the review, which the orchestrator names as
  such. A path whose status alone changed, staged say, is listed by its new line only. When no line
  is new or gone, `drift_status` says so in one line and names what may have changed: a file inside
  an untracked directory of the launch, a file already uncommitted then, or a commit.
- The launcher never asks about untracked files or startup dialogs; `--plan` is documented as a path
  or free text.
- `config.example.yaml`: every profile offers the agent's auto mode next to yolo, one of the two
  commented out; auto mode is the active default (`--permission-mode auto` for claude and grok,
  `--approve-for-me` for codex, plus `--add-dir` for the run directory). Checked with a real run:
  reviewers, orchestrator and fixer all in auto mode.
- README: the auto mode / yolo table in Configure, the `args` rule, the ` ❓` entry in Troubleshooting.

### Fixed
- An untracked file git could not hash stopped the run: one nobody can read (a `chmod 000` file, a
  root-owned file from a Docker bind mount), a name that starts with `"`, or a file deleted meanwhile
  made `run start-reviewers` fail before any agent started, and `collect` fail during the run. The
  drift check now reads the untracked files itself, with no clean filter of `.gitattributes`, and
  describes a file it cannot read by its size and mtime.
- An untracked file whose name is not UTF-8 or holds a CR, such as a Latin-1 `café.py` or macOS's
  `Icon\r`, was dropped from the working-tree scope: the reviewers' list, `untracked.txt` and the
  launch summary's count missed it, and so did the drift check. Such a name is now listed quoted as
  git quotes a path: `"caf\351.py"`, `"Icon\r"`.

## [0.1.0] - 2026-09-10

### Added
- `herdr-review launch`: preflight, run directory, orchestrator tab and agent inside herdr.
- `herdr-review run …`: start-reviewers, wait, prompt, fail, collect, start-fixer, notify, phase, autodecide, finish.
- `herdr-review status`, `herdr-review profiles`.
- Prompts: orchestrator protocol (six phases), reviewer prompt, fixer task skeletons.
- `skills/review/SKILL.md` launcher for Claude Code, Grok, Codex, OpenCode and other Agent Skills hosts.
- `skills/auto-decide/SKILL.md`: switch a running review to automatic decisions without leaving your own
  session; «авто» answered in the orchestrator's pane does the same.
- Layouts: one tab per agent (default) or a pane grid in the orchestrator's tab.
- README: install and launch instructions per host (Claude Code, Grok, Codex, OpenCode), the Codex
  sandbox caveat, where `config.example.yaml` lives after a marketplace install.
