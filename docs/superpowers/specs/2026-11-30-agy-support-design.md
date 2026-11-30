# agy (Antigravity CLI) agents — design

Date: 2026-11-30. Branch: `feat/agy`. The owner chose the approach and approved the design in two parts in
brainstorming; this document records it for the implementation plan. Items marked **(call)** were not discussed: the
designer settled them and the owner may overrule them.

## Summary

An agent of kind `agy` (Antigravity CLI) will work as reviewer, orchestrator and fixer, in agy's auto mode by default,
like a claude agent does. herdr can already start it, but herdr-review has nothing for it: the first run in a
repository stops at agy's trust dialog, agy's sandbox hides herdr and the runner, and herdr reports an agy agent
`done` while it waits for a confirmation or for its own background task.

Each agy agent gets session-only settings that trust the repository and install a **sensor** as its status line. agy
hands its status line a JSON payload on every state change; the sensor keeps the state fields in the run directory,
and the runner reads them to mark the agent `blocked` or keep it `working`. The prompts tell agy agents which commands
must leave the sandbox, and the orchestrator learns agy's dialogs.

## Intent

The owner has a Google subscription that works only through Google's own harness, Antigravity CLI (`agy`), not
through Claude Code, and wants Google models in review runs next to the others. A run whose reviewers, orchestrator
and fixer are agy agents must finish like a claude run: no dialog left for a human, and only disputed issues asked.

## Goals

1. `kind: agy` works in all three roles, in both layouts.
2. The example profile runs agy in auto mode; yolo (`--dangerously-skip-permissions`) is the commented line.
3. The runner knows when an agy agent waits for a confirmation or for its own background work, whatever its screen
   shows.
4. herdr-review never modifies the user's agy settings; the repository is trusted for the session only.
5. Other kinds behave as before.

**Anti-goals** — each makes the feature a failure even if it "works": the runner typing text into an agy dialog; a
reviewer failed or re-prompted while it still works; a normal run that needs a human to click through agy dialogs;
anything written into `~/.gemini/`.

**Non-goals:** launching a review from an agy session (skills for agy as a host) — a separate task; the `gemini`
kind; reports to herdr upstream.

## Constraints

- agy 1.5.20 and herdr 0.9.5 are what was checked. herdr-review needs no herdr integration for agy: herdr's own
  `antigravity-cli` hook only reports the session id; the state comes from screen detection.
- agy's auto mode runs commands in a sandbox that no setting turns off.
- The agents of a run share the user's working tree and machine, as the other kinds do; heavy commands go through
  `herdr-review exclusive`.

## Background: what a live agy does

Observed on 2026-11-30 with agy 1.5.20 in throwaway sessions on `gemini-3.8-flash-low`, herdr 0.9.5 (detection
manifest `agy` 2026.10.05.1), plus the official docs (`antigravity.google/docs/cli/…`). The "docs" label marks what
comes only from there.

### Permission modes and the sandbox

- Since 1.5.7 agy starts in auto mode where it is available (docs); auto mode needs a personal account, business and
  enterprise accounts fall back to default mode (docs).
- Auto mode runs commands sandboxed even with `enableTerminalSandbox: false`. In the sandbox: environment variables
  are kept; `herdr` answers `server_not_running` (its socket is out of reach); the runner under `/opt` was `No such
  file or directory`; `git commit` fails with `.git/index.lock: Read-only file system`; there is no network.
- The tool's error says: `you can run the command again with BypassSandbox set to true to request explicit user
  permission`. With `BypassSandbox: "true"`, auto mode ran `herdr agent get`, `"<runner>" exclusive …` and `git
  commit` without a prompt; `rm -rf` of a directory outside the workspace prompted.
- The file tools edit the workspace without prompts; creating a file outside it prompts (with
  `allowNonWorkspaceAccess: false`, agy's default). A directory given with `--add-dir <absolute path>` is writable
  without prompts; `--add-dir '~/…'`, as herdr passes it, is not: agy does not expand `~`.
- With `--dangerously-skip-permissions` nothing is sandboxed or asked, though the status line still says `auto`.

### Trust

agy asks about a folder it does not trust:

```
Accessing workspace:
<path>
Do you trust the contents of this project?
Antigravity CLI requires permission to read, edit, and execute files here.
> Yes, I trust this folder
  No, exit
  ↑/↓ Navigate · enter Confirm
```

Trust is per exact path: a trusted parent does not cover a repository below it. Confirming saves the path into
`trustedWorkspaces` of `~/.gemini/antigravity-cli/settings.json`.

### Session settings

`--settings <JSON or file>` — "Settings for this session only, never saved" (`agy --help`; not in the docs). Checked:
`trustedWorkspaces` from it skips the trust dialog, `statusLine` from it replaces the user's, and the user's
`settings.json` stays unchanged.

### Dialogs

A command (auto mode, outside the sandbox):

```
Reason: Deleting … permanently removes a pre-existing directory …
Requesting permission for:
   rm -rf …

Run this command?
> 1. Yes, run command
  2. Yes, and always allow in this conversation for commands that start with '…'
  3. Yes, and always allow for commands that start with '…' (Persist to settings.json)
  4. No, cancel

  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command
esc to cancel
```

A file outside the workspace:

```
Reason: outside workspace

Allow creation of this file?
> 1. Yes, allow creation
  2. Yes, and always allow non-workspace access
  3. No, deny creation

  ↑/↓ Navigate · f full diff
esc to cancel
```

`No` ends the turn (`⎿ Interrupted · What should Antigravity CLI do instead?`). Keys are applied asynchronously: a
screen read right after `send-keys` can show the cursor midway.

### herdr's detection of agy

- The file dialog matches no rule: herdr reports `idle`/`done` while agy waits.
- The command dialog is matched only in the bottom two non-empty lines: any extra line under agy's footer (a status
  line of two lines, or one stacked under the footer) hides it.
- The trust dialog is matched.
- With the footer replaced by an empty status line, herdr still reported `working` (by its spinner rule), and
  `agent prompt --until working` succeeded.

### Background tasks

A command that outlives the tool's `WaitMsBeforeAsync` (the model chose 5000–10000 ms) moves to the background, and
the tool tells the agent to go on or end its turn. In the probe the agent ran `sleep 40`, set itself a 35 s timer
(the `schedule` tool) and ended its turn: herdr `done`, agy's own `agent_state: idle`, `task_count: 2`. It woke when
the command ended and again when the timer fired. The task panel under the input shows `● [09:09:33] sleep 40;
echo finished-D running`.

### The status line

agy runs the `statusLine` command on every state change, several times a second while busy, and hands it JSON on
stdin. It runs outside the sandbox, with the pane's environment (checked: it sees `/opt` and talks to herdr). The
fields herdr-review needs:

| Field | Observed |
|---|---|
| `agent_state` | `authenticating`, `idle`, `working`, `tool_use` |
| `tool_confirmation_pending` | `true` while a command or file dialog is up; absent otherwise |
| `task_count` | number of background tasks, timers included; absent when none |
| `pending_input_count`, `subagents[].status` | not observed; taken from a status line script that reads them |

The payload also holds the account email, plan and quota. Without `stack_with_default` (default `false`) the command's
output replaces agy's footer.

### Other

- agy loads `GEMINI.md`/`AGENTS.md`, not `CLAUDE.md` (docs; confirmed by probe).
- agy added no trailer to a commit.
- `--model` takes the ids of `agy models` (`gemini-3.8-flash-low`).

## herdr-review 0.6.0 with `kind: agy`

- `launch` accepts it (`agy` in PATH, herdr knows the kind).
- `dialogs.recognize()` takes agy's trust dialog for Claude Code's (`CLAUDE_TRUST` matches "Yes, I trust this
  folder"), finds no `❯` and gives up: a reviewer or the fixer is `blocked-start`, an agy orchestrator fails the
  launch.
- `~` in `--add-dir` reaches agy literally.
- `_background_work` knows the wrapper registry and grok's status line; an agy agent's own tasks are invisible.
- `prompt` and `collect`'s re-prompt send text without looking at dialogs herdr does not recognise.
- The prompts say nothing of a sandbox.

## Approaches

1. **Auto mode and a status-line sensor — chosen.** agy runs as claude does, with its own judgement of risky
   commands; the prompts send the commands the sandbox blocks outside it; the runner reads agy's own state. Cost: the
   most code; the sensor takes agy's status line in the run's tabs; whether auto mode approves the orchestrator's
   herdr commands is unproven until a full run.
2. **Yolo and the sensor.** No sandbox, no `BypassSandbox` rules: simpler and surer. But only the prompt keeps an
   agent from writing into the repository, and only the drift check notices afterwards.
3. **Auto mode and screen reading, as for grok.** No new mechanism, but fragile: agy's dialogs and task panel move
   with the user's status line, the pane's width and agy's version, and herdr already misses dialogs.

The owner chose 1: it matches how claude agents run (auto mode by default), and the sensor does not depend on what
the screen shows.

## Design

### 1. Launch: session settings and arguments (`kinds.py`, `launch.py`)

For every agy agent of the run (reviewers, orchestrator, fixer) `launch` writes
`<run_dir>/agy/<agent>.settings.json` (directory 0700, files 0600):

```json
{
  "trustedWorkspaces": ["<repo>"],
  "statusLine": {"type": "command", "command": "<the sensor, below>"}
}
```

- `<repo>` is the path the agents start in (`gitutil.repo_root`); when `os.path.realpath` of it differs, both are
  listed **(call)**.
- No `stack_with_default`: the sensor's output takes the footer's place.
- The status line the sensor chains to is the user's own: the `statusLine` command (type `command`) of the profile's
  `--settings`, else of `~/.gemini/antigravity-cli/settings.json`, read once at launch and never written. Neither →
  no chain.

The arguments of an agy agent (as recorded in `run.json` and passed to `herdr agent start`):

- `--settings <run_dir>/agy/<agent>.settings.json`;
- `--add-dir <run_dir>`, so the agents write reviews, reports and scratch files without prompts; only this run's
  directory, as the OpenCode session config allows only it. A profile need not add `runs_dir`;
- then the profile's `args`, with `~` expanded in the values of `--add-dir` and `--settings` (both `--flag value` and
  `--flag=value`) and without the profile's own `--settings`.

A profile's `--settings` (inline JSON object, or a file path relative to the repository) is **merged** into the
agent's settings file: all its keys are kept, `trustedWorkspaces` is the union, `statusLine` is the sensor. (claude
keeps a profile's `--settings` and adds nothing; here that would leave the runner blind.) A value that is not a JSON
object, or a file that cannot be read, is a `LaunchError` naming the profile, raised in preflight before the run
directory exists; repeated `--settings`: the last wins **(call)**.

`--mode` stays the profile's business: nothing is added.

### 2. The sensor (`herdr-review sensor`)

A subcommand that agy runs as its status line: it gets the state file's path and the chained command, if any. Hidden
from `--help` and quick to start (it runs several times a second) **(call)**. The command line in the settings file
must survive spaces in paths.

1. Read the JSON payload from stdin.
2. Write the state file `<run_dir>/agy/<agent>.state.json` atomically, mode 0600:

   ```json
   {"agent_state": "idle", "confirm": false, "tasks": 0, "pending_input": 0, "subagents": 0, "at": "<now_iso>"}
   ```

   `confirm` is `tool_confirmation_pending is true`; `tasks` is `task_count`, `pending_input` is
   `pending_input_count`, `subagents` counts entries with `status == "running"` (0 when absent). Nothing else of the
   payload is stored: it holds the account email and quota.
3. Run the chained command with `sh -c`, the same stdin and a 2 s timeout, and print the first non-empty line of its
   output; without a chain, or on any failure, print nothing. Only one line: an extra one hides agy's command dialog
   from herdr.
4. Always exit 0. Input that is not a JSON object writes nothing.

Runs may overlap: an older run must never overwrite a newer one's state (compare a start-of-process
`time.monotonic_ns()` stored in the file, under an flock) **(call)**.

### 3. The runner (`runner.py`)

For agents of kind `agy` the runner reads the state file. Missing or unreadable → the agent is judged by herdr alone,
as today, and `runner.log` says so once per agent.

- **A confirmation** (`confirm` true, the agent not gone): the agent is `blocked` — `blocked-start` stays — whatever
  herdr reports, with reason `agy waits for a confirmation`; `background` is cleared. The tab shows ` ❓`; `run wait`
  reports it as any other block (the call that first sees the change returns `state_change`, later calls `blocked`).
- **Busy.** Under herdr's quiet statuses (`idle`, `done`, `unknown`), after the wrapper registry: agy is busy while
  `tasks`, `subagents` or `pending_input` is above zero, or `agent_state` is a value other than `idle`.
  `background` says so (`agy: 2 background tasks`, `agy: 1 background task, 1 subagent`, `agy: working`). The signal
  has grok's bound and grace: at most 30 minutes in a row without a build-queue command
  (`SCREEN_BUSY_LIMIT_SEC`), 30 s of grace afterwards (`BUSY_GRACE_SEC`); the existing status.json fields serve both
  **(call)**.
- **Nothing is typed into a dialog.** Before every prompt to an agy agent (`_send_review_prompt`, `run prompt`,
  `collect`'s re-prompt) the runner reads the state file; with `confirm` true nothing is sent, the agent becomes
  `blocked`, and the call reports it. A refused `run prompt --retry` counts no retry **(call)**. herdr accepts a
  prompt to an agent whose dialog it does not recognise, and the text would land in the dialog.

`collect` already looks at a quiet reviewer again before it judges it, so it gets both rules through that look.

The orchestrator is not observed by the runner, so the two other places that type into it check its state file
themselves **(call)**: agy's command dialog opens with the cursor on `Yes, run command`, and the Enter after a typed
message would approve it.

- `launch`, before it sends the orchestrator its prompt and before its retry: with `confirm` true it sends nothing
  and fails the launch, naming the tab where agy waits.
- `run autodecide` records the mode as today and, for an agy orchestrator whose state says `confirm`, adds
  `"orchestrator_confirm": true` to its JSON. `skills/auto-decide/SKILL.md` then does not prompt: it tells the user to
  answer the dialog in the orchestrator's tab; the orchestrator reads the new mode on its next runner call.

### 4. Startup dialog (`dialogs.py`)

`recognize()` knows agy's trust dialog ("Do you trust the contents of this project?") and tests it before Claude
Code's. With the session settings it should never show. When it does, the runner does **not** answer it **(call)**:
confirming saves into the user's `settings.json`. The agent fails with a reason that says so and tells the user to
check agy's version or trust the repository once by hand; an agy orchestrator fails the launch with it. Both start
paths refuse it: `resolve_startup_dialog` (herdr says not ready) and `mcp_check`, which looks at the screen after a
successful start and refuses only Claude Code's MCP dialog today — a dialog herdr missed there would take the prompt.

### 5. Prompts

A block for agy agents, empty for other kinds: in `reviewer.md` for each agy reviewer, in the fixer's task skeletons
when the fixer is agy, in `orchestrator.md` when the orchestrator is agy. The wording is the builder's; it must say:

For reviewers and the fixer:

- Your shell runs commands in a sandbox that cannot reach herdr or the runner, keeps `.git` read-only and has no
  network. Set `BypassSandbox` to true from the first call for `"<runner>" exclusive …`, `git add`, `git commit`, and
  any command that needs the network or files outside the repository and the run directory.
- A command may move to the background. Unlike the heavy-command rules, you may then end your turn: you are woken
  when it ends. Set no timer to poll it. Write your result and reply DONE only after every command you started has
  ended and you have read its output.
- agy does not load `CLAUDE.md`: read the repository's `CLAUDE.md` files (the root's and those of the directories
  you work in) and `.claude/rules/`, if present, and follow them.

For the orchestrator:

- Run every `"<runner>" …` and `herdr …` command with `BypassSandbox` set to true.
- `run wait` moves to the background: end your turn, you are woken when it ends; set no timer and start no second
  `run wait`.
- Read `CLAUDE.md` as above.

### 6. The orchestrator's rules for agy (`orchestrator.md`)

Under Phase 2's `blocked`:

- agy's dialogs are known by their question and by the key hint that starts `↑/↓ Navigate` — not by an `esc to
  cancel` footer, whose place the sensor's line takes. A command (`Requesting permission for:` … `Run this command?`)
  or a file (`Allow creation of this file?`) is decided by the existing rules. Confirm with `enter` while the cursor
  `>` is on the first option. Refuse: move with `down` to the `No` option, read the screen to see the cursor
  there, then `enter`. Never choose an "always allow" option: one of them is saved into the user's `settings.json`.
  A refusal ends that agent's turn, so the prompt that follows reaches it.
- A question (`esc Skip`): `esc`, then answer with `herdr agent prompt`.
- agy asking to trust the folder: `run fail`.

Where Phase 2 speaks of `background`, agy's background task stands next to grok's. "Never press a key in a tab with a
running background task" already covers agy through `background`. Phase 1's list of trust dialogs the runner answers
stays; agy needs none.

### 7. Example config and documentation

- `config.example.yaml`: a profile, default preset unchanged **(call)**:

  ```yaml
  agy:
    kind: agy                    # Antigravity CLI; `agy models` lists the model ids
    args: [--model, gemini-4-neon-high, --mode, auto]
    # args: [--model, gemini-4-neon-high, --dangerously-skip-permissions]
  ```

  with a comment on the session settings, the sandbox, and that no `--add-dir` is needed.
- README: requirements (checked with agy 1.5.20; auto mode needs a personal account, otherwise use yolo); the mode
  table; an "Antigravity CLI" paragraph (session settings and sensor, the user's settings untouched, the run directory
  added, `~` expanded, sandbox and `BypassSandbox`, `CLAUDE.md` through the prompt, dialogs and background tasks);
  troubleshooting for the trust failure and for an agy tab marked ` ❓` while herdr shows `done`.
- `tests/SMOKE.md`: a run with agy in all three roles. `CHANGELOG.md`: as the repository does it.

## Testing

Unit tests (`tests/unit`):

- agy arguments and settings files: `--add-dir`, `~` expansion in both forms, the profile's `--settings` merged
  (inline, file, `=` form) and its errors; other kinds unchanged.
- The sensor: only the listed fields stored (a payload with an email leaves no trace of it), junk input, the chained
  command's first line, its timeout and failure, exit 0, ordering.
- Runner: `confirm` → `blocked` under each herdr status; tasks and non-idle states → `working` with `background`;
  idle without tasks → herdr's status; no state file → today's behaviour; the 30-minute bound and the grace; no
  prompt sent while `confirm`; `collect` neither re-prompts nor fails such an agent; other kinds unchanged.
- `dialogs`: agy's trust screen is agy's, not Claude's, and gets no keys, on both start paths.
- `launch` sends no prompt to an agy orchestrator that waits for a confirmation; `run autodecide` reports it.
- Prompts: the agy block only for agy agents (reviewer, orchestrator, fixer skeletons); the agy rules in
  `orchestrator.md`.
- The example config still loads.

Bats: a run with an agy reviewer through the fake herdr, state files written by the test.

## Verification on a live agy

Early, before the runner work, with no model calls (the status line runs at startup): the settings file's `statusLine`
command runs through a shell as written, with a space in a path; the chained user status line shows.

At the end, with the owner's consent (it uses their quota): a full run with agy as reviewer, orchestrator and fixer on
`gemini-3.8-flash-low` in a small test repository. It must show:

- auto mode approves the orchestrator's `herdr agent …` and runner (`run …`, `status`) commands sent with
  `BypassSandbox`. If it prompts, add `permissions.allow` rules for exactly `herdr agent` and the runner's `run` and
  `status` to the orchestrator's settings file — never for `exclusive`; if that fails too, the README recommends yolo
  for an agy orchestrator;
- herdr sees the agy agents `working` with the sensor installed, and `launch`'s `agent prompt --until working`
  succeeds;
- how the dialogs look in a run's tab (the sensor's line in the footer's place);
- whether sandboxed shell commands write into the run directory (the reviewer's `git clone` into scratch);
- `run wait` in the background wakes the orchestrator;
- `esc` interrupts a stuck agy agent;
- what a question dialog looks like, and whether `tool_confirmation_pending` covers it;
- no trust dialog, and the user's `settings.json` unchanged.

## Limitations

- The sensor relies on the status-line payload; if a new agy renames its fields, the runner falls back to herdr and
  its blind spots.
- Nobody answers a dialog of the orchestrator itself; herdr may not even mark its tab.
- herdr's own tab status and notifications can say `done` for an agy agent that waits; the runner's labels are right.
- A background task that never ends keeps the agent `working` for 30 minutes.
- A repository's `.agents/mcp_config.json` was not checked.
- Business and enterprise agy accounts have no auto mode.
- A user who replaces the status line inside an agy tab (`/statusline`) stops the sensor.

## Out of scope

Launching a review from an agy session; herdr upstream reports (the file dialog matches no rule; an extra status line
hides the command dialog); changes to the `gemini` kind or the example's default preset.
