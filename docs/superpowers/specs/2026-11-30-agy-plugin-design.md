# Antigravity (`agy`) Plugin Host Adaptation — Design

## Intent and Why

Make `/herdr-review:review` and `/herdr-review:auto-decide` install and run from Antigravity CLI (`agy`) inside a `herdr` pane with the same UX as Claude Code. `v0.7.0` already added `agy` as a review participant (reviewer, orchestrator, fixer); this change adds `agy` as a first-class plugin host.

## Goals

- Ship a native Antigravity manifest (`.antigravity-plugin/plugin.json`) that passes `agy plugin validate --strict` with zero errors and zero warnings.
- Make both skills (`skills/review/SKILL.md` and `skills/auto-decide/SKILL.md`) work reliably from `agy`: literal runner path across stateless shell calls, `BypassSandbox: true` when sandboxed, `ask_question` for interactive setup, and waiting cleanly when long commands move to the background.
- Cover manifest schema, version/metadata parity, skill frontmatter, key `agy` instructions, and live `agy plugin validate --strict --json` in the unit test suite (`tests/run.sh`).
- Document Antigravity CLI installation, usage, and smoke testing in `README.md` and `tests/SMOKE.md`.

## Non-Goals

- Changing `agy` participant behavior (`herdr_review/agy.py`, `sensor.py`, `prompts/agy*.md`) shipped in `v0.7.0`.
- Supporting Antigravity App (the desktop app runs outside a `herdr` pane, so `HERDR_ENV=1` is unavailable).
- Modifying the Python CLI (`herdr_review/*.py`, `bin/herdr-review`): already verified compatible with `agy` as host (`ANTIGRAVITY_*` env vars do not leak into spawned tabs, `plan_reference()` already copies external plan files, and `launch` prints the full runner path in `статус:`).
- Updating the separate `zinin/agent-plugins` marketplace repository.

## Anti-Goals

- Breaking Claude Code, Grok, Codex, or OpenCode host behavior.
- Adding a plugin-wide `rules/AGENTS.md` that loads into unrelated `agy` conversations.
- Relying on `$HR` persisting across shell tool calls or wrapping runner commands in `$(...)`/redirections that disable `agy` prefix permission rules.
- Polling background tasks or reporting launch results before `herdr-review launch` exits.

## Constraints

- In `agy`, each `run_command` executes in a fresh shell (variables do not persist), caps synchronous wait at 10 s (`WaitMsBeforeAsync <= 10000`, backgrounding `launch` and `herdr agent prompt --wait`), and blocks paths outside the workspace plus `$HERDR_SOCKET_PATH` when the terminal sandbox is active (`--mode auto` or `--sandbox`).
- `BypassSandbox` is only exposed on `run_command` when the sandbox is active; skill instructions must qualify it so non-sandboxed `agy` sessions are not confused.
- `agy` exposes a skill's path in `<skills>` rather than injecting a Claude Code `Base directory` header on slash-command invocation, and does not add a plugin's `bin/` directory to `PATH`.
- Native Antigravity plugins omit `hooks.json` when unused and keep each `SKILL.md` body under `agy`'s 24,000-byte load limit (currently ~4 KB and ~3 KB).

## Approaches

- **Ruled out — rely on `agy plugin install` converting `.claude-plugin/plugin.json`:** fails `agy plugin validate --strict`, cannot load natively from a local plugin directory, diverges from sibling plugins (`atlassian-scout`, `session-relay`), and leaves all skill runtime gaps unfixed.
- **Ruled out — add plugin `rules/AGENTS.md`:** injects instructions into every `agy` session across all projects, wasting context.
- **Approach 1 (Selected) — Native `.antigravity-plugin/plugin.json` + inline cross-host `SKILL.md` updates:** single source of truth across all hosts, zero extra tool calls on invocation, ~6–10 lines added per skill, matching `atlassian-scout` and `session-relay`.
- **Approach 2 — Native manifest + separate `references/antigravity.md` per skill:** keeps `SKILL.md` marginally shorter for other hosts, but adds an extra `read_file` call on every `agy` invocation and risks the model skipping the reference file after slash-command injection.

Approach 1 was chosen because the `agy`-specific rules are brief and inline instructions are faster and more reliable.

## Decided Design

- **Manifest (`.antigravity-plugin/plugin.json`):** Native manifest with `"$schema": "https://antigravity.google/schemas/v1/plugin.json"`, metadata and `version` in parity with `.claude-plugin/plugin.json` and `herdr_review/__init__.py`, plus `suggestedPrompts`. No root `plugin.json` and no `hooks.json`.
- **`skills/review/SKILL.md`:**
  - Resolve the runner to a literal absolute path (`<plugin_root>/bin/herdr-review`, two levels up from this skill's `SKILL.md` directory — from `<skills>` in Antigravity or the skill base directory in Claude Code — falling back to `command -v herdr-review`) and substitute that literal path into every subsequent command instead of `$HR`.
  - When running in Antigravity's terminal sandbox (`BypassSandbox` available), pass `BypassSandbox: true` from the first call for all runner and `herdr` commands, invoking them directly without `$(...)` or redirections.
  - Step 4: include `ask_question` (Antigravity) alongside `AskUserQuestion` (Claude Code) and `ask_user_question` (Grok) for all four questions (including `Autodecide` «да / нет»). Apply 4-option pagination only on hosts whose question tool caps options (such as Claude Code); on `agy`, display all profiles in one list when there are more than four.
  - Step 6: if `launch` moves to the background (e.g. after 10 s in Antigravity), wait for its completion notification without polling or reporting early, then handle exit 0 / exit 1 as specified.
- **`skills/auto-decide/SKILL.md`:**
  - Same literal runner path resolution and Antigravity sandbox guidance (`BypassSandbox: true`, direct commands without shell wrappers) for all runner and `herdr` calls.
  - Step 4: if `herdr agent prompt --wait` moves to the background on Antigravity, wait for its completion notification before Step 5.
- **Tests (`tests/unit/test_plugin.py`):** Verify `.antigravity-plugin/plugin.json` schema, absence of root `plugin.json`/`hooks.json`, parity with `.claude-plugin/plugin.json` and `herdr_review.__version__`, skill frontmatter and `agy` instructions in both skills, and live `agy plugin validate --strict --json` (0 errors, 0 warnings, `skills == 2`, `hooks == 0`; skipped cleanly when `agy` is not on `PATH`).
- **Docs (`README.md`, `tests/SMOKE.md`):** Add Antigravity CLI (`agy`) to the intro host list, `Install` (`agy plugin install https://github.com/zinin/herdr-review` / local checkout / `~/.gemini/config/plugins/herdr-review`, noting CLI-in-`herdr` only, not Antigravity App), `Usage` table (`/herdr-review:review`, `/herdr-review:auto-decide`), external plan files note (including Antigravity artifacts), and a new real-`herdr` smoke check in `tests/SMOKE.md`.

## Left to the Builder

- Exact prose in `skills/review/SKILL.md`, `skills/auto-decide/SKILL.md`, `README.md`, and `tests/SMOKE.md`.
- Exact `keywords` list shared by both plugin manifests and the `suggestedPrompts` entries in `.antigravity-plugin/plugin.json`.
- Internal organization of `tests/unit/test_plugin.py`.
