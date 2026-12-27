# herdr-review

Multi-agent code review, parallel design/plan review, and superpowers plan delegation orchestrated inside [herdr](https://herdr.dev). Every participant is a visible, interactive agent in its own herdr tab: in code review, N **reviewers** (any agent kind and model), one **orchestrator** that drives them, and one **fixer** that commits the fixes; in design review, N read-only reviewers critiquing your design, plan, or brainstorming draft while your current session triages and applies fixes directly; in delegation, one interactive tab executing an approved plan via `superpowers` while your current session stays free.

The plugin is five [Agent Skills](https://agentskills.io) — `review` launches a code review, `done` audits a finished code review or delegated plan execution against the current session's context, walks through its open questions one at a time and closes its tabs, `design-review` runs a parallel design/plan review, `delegate` hands plan execution to a clean herdr tab, and `auto-decide` switches a running review to automatic decisions — and the `herdr-review` CLI behind them. The skills run in Claude Code, Grok, Antigravity CLI (`agy`), Codex, OpenCode and any other host that reads Agent Skills; the reviewers, orchestrator, fixer, and delegated agents can be any agent herdr starts.

## Requirements

- herdr ≥ 0.9.0 with a running server; the launching session must be a herdr-managed pane (`HERDR_ENV=1`).
- Python ≥ 3.11 with PyYAML; git.
- The agent CLIs you want to use in PATH (`claude`, `codex`, `gemini`, `grok`, `opencode`, `agy`, …). `herdr agent start --help` lists every kind herdr can start.
- For kind `opencode`: OpenCode 2.x, and herdr's opencode integration (`herdr integration install opencode`); without it herdr reads an opencode agent's state from its screen, less exactly.
- For kind `agy` (Antigravity CLI): checked with agy 1.5.20 and herdr 0.9.5. agy's auto mode needs a personal account; business and enterprise accounts fall back to its default mode, so use yolo there.

## Install

### Claude Code

```
/plugin marketplace add zinin/agent-plugins
/plugin install herdr-review@zinin
```

Upgrade with `claude plugin marketplace update zinin` and `claude plugin update herdr-review`. A checkout works without the marketplace: `claude --plugin-dir /path/to/herdr-review`. Claude Code puts the plugin's `bin` on PATH in its sessions, so `herdr-review` resolves there.

### Grok

Nothing to install: Grok loads every plugin Claude Code has installed (`~/.claude/plugins/installed_plugins.json`), and `grok inspect` lists all five skills under `herdr-review`. Without Claude Code, `grok plugin install zinin/herdr-review`. Grok exposes the skills as `/herdr-review:review` — the bare `/review` is Grok's own command — `/herdr-review:done`, `/herdr-review:design-review`, `/herdr-review:delegate`, and `/auto-decide` (`/herdr-review:auto-decide`).

### Antigravity CLI (`agy`)

```bash
agy plugin install https://github.com/zinin/herdr-review
# or from a local checkout:
agy plugin install /path/to/herdr-review
```

You can also place the plugin directory directly under `~/.gemini/config/plugins/herdr-review` (global) or `.agents/plugins/herdr-review` (workspace). Antigravity loads the native `.antigravity-plugin/plugin.json` manifest and exposes `/herdr-review:review`, `/herdr-review:done`, `/herdr-review:design-review`, `/herdr-review:delegate`, and `/herdr-review:auto-decide`. `agy plugin` has no update command: upgrade with `agy plugin uninstall herdr-review` followed by the same `agy plugin install`, and remove the plugin with `agy plugin uninstall herdr-review`.

The skills require a herdr-managed terminal pane (`HERDR_ENV=1`), so they run in Antigravity CLI (`agy`) inside herdr — not in Antigravity App, which runs outside herdr. In sandboxed modes (`--mode auto`, `--sandbox`), the skills request `BypassSandbox: true` for runner and `herdr` calls. The skills find `bin/herdr-review` in the plugin directory themselves; to call `herdr-review` directly from a shell pane, see "The CLI in a shell" below.

### Codex and OpenCode

Both read `~/.agents/skills` and follow symlinks:

```bash
git clone https://github.com/zinin/herdr-review.git /path/to/herdr-review
ln -s /path/to/herdr-review/skills/review ~/.agents/skills/herdr-review
ln -s /path/to/herdr-review/skills/done ~/.agents/skills/herdr-review-done
ln -s /path/to/herdr-review/skills/design-review ~/.agents/skills/herdr-review-design-review
ln -s /path/to/herdr-review/skills/delegate ~/.agents/skills/herdr-review-delegate
ln -s /path/to/herdr-review/skills/auto-decide ~/.agents/skills/herdr-review-auto-decide
```

The Claude Code cache (`~/.claude/plugins/cache/zinin/herdr-review/<version>`) serves as the link target too, but its path carries the version and moves on every update.

- **Codex** recognises the plugin manifest behind the link and namespaces the skills: `$herdr-review:review`, `$herdr-review:done`, `$herdr-review:design-review`, `$herdr-review:delegate`, and `$herdr-review:auto-decide` (`/skills` lists them). Its sandbox blocks the herdr server socket, so `herdr-review` and `herdr` commands run only outside it: approve the escalation Codex asks for, or start Codex with `--sandbox danger-full-access`.
- **OpenCode** lists them as `review`, `done`, `design-review`, `delegate`, and `auto-decide` (`opencode debug skill`). Skills have no slash form there: ask in plain words ("run a herdr review with the default preset", "run a design review with codex"), and the agent loads the skill through its `skill` tool.

Any other host that reads Agent Skills takes the same links; the skill names come from the `SKILL.md` frontmatter.

### The CLI in a shell

`bin/herdr-review` runs from the checkout without installation. To call it from a shell pane outside Claude Code, link it into PATH: `ln -s /path/to/herdr-review/bin/herdr-review ~/.local/bin/herdr-review`.

### Upgrading across multiple hosts

If you have `herdr-review` installed in **multiple hosts** on the same machine (**Claude Code**, **`agy`**, **Grok**, **Codex**, **OpenCode** — or a separate checkout linked into `~/.local/bin/herdr-review`), update all installations together. An older `close` only recognises legacy `<prefix>-<run_id>:` tab labels: running an older `close` against a run with the semantic tab format (`dl: <title>`, `rv <title>: orch`, `dr: <title>`, `dr <title>: <profile>`) treats its tab as foreign, leaves it open, and still records `closed_at` (so a newer `/herdr-review:done` will then skip closing it).

## Configure

The config is `~/.config/herdr-review/config.yaml` (`$XDG_CONFIG_HOME` is honoured; `HERDR_REVIEW_CONFIG` overrides the path). Start from the example in the plugin directory — the checkout, `~/.claude/plugins/cache/zinin/herdr-review/<version>/` after a Claude Code marketplace install, or `~/.gemini/config/plugins/herdr-review/` after `agy plugin install`:

```bash
mkdir -p ~/.config/herdr-review
cp config.example.yaml ~/.config/herdr-review/config.yaml
chmod 600 ~/.config/herdr-review/config.yaml
```

Three sections: **profiles** (what an agent is), **presets** (which profiles make a review), **settings**.

```yaml
profiles:                        # a profile = herdr agent kind + CLI args + env;
  claude-opus:                   # the same profile can be a reviewer, the orchestrator or the fixer
    kind: claude                 # a kind from `herdr agent start --help`; its executable must be in PATH
    args: [--model, opus, --permission-mode, auto]
    # args: [--model, opus, --dangerously-skip-permissions]          # yolo: swap the comments
  codex:
    kind: codex
    args: [-m, gpt-5.5, -c, model_reasoning_effort=high, --approve-for-me, --add-dir, "~/.local/state/herdr-review/runs"]
    # args: [-m, gpt-5.5, -c, model_reasoning_effort=high, --dangerously-bypass-approvals-and-sandbox]
  grok:
    kind: grok
    args: [-m, grok-4.6, --permission-mode, auto]
    # args: [-m, grok-4.6, --always-approve]
  mimo:                          # OpenCode 2: its TUI has no --model, so the model goes into its config
    kind: opencode
    env:
      OPENCODE_CONFIG_CONTENT: '{"model": "xiaomi-token-plan-sgp/mimo-v2.6-pro"}'
    # args: [--auto]             # yolo
  glm:                           # an alt-provider model: the claude kind plus env
    kind: claude
    args: [--model, glm-5, --dangerously-skip-permissions]   # the classifier is a model call too: auto mode untested here
    env:
      ANTHROPIC_BASE_URL: https://api.z.ai/api/anthropic
      ANTHROPIC_AUTH_TOKEN: "${ZAI_TOKEN}"   # ${VAR} expands from the launcher's environment

presets:
  default:                       # `/herdr-review:review default`; also `launch` without --preset
    reviewers: [claude-opus, codex, grok]
    orchestrator: claude-opus
    fixer: claude-opus

settings:
  layout: tabs                   # tabs: one tab per agent | grid: panes in the orchestrator's tab
  autodecide: false              # true: the orchestrator decides disputed issues itself
  scope: auto                    # auto: the branch's commits, else the working tree | commits | worktree
  close_agents_on_finish: false  # true: close the reviewer and fixer tabs when the run ends
  checkin_sec: 300               # how often `run wait` hands control back to the orchestrator
  runs_dir: ~/.local/state/herdr-review/runs
```

Each profile's `args` is one of two lines, the other commented out. **Auto mode** (active in the example): the CLI's own classifier or sandbox judges every action, and what it does not allow becomes a dialog in the agent's tab that the orchestrator answers (the tab shows ` ❓` until it does). **Yolo**: everything is approved in advance; for a throwaway VM or container.

| kind | auto mode | yolo |
|---|---|---|
| `claude` | `--permission-mode auto` | `--dangerously-skip-permissions` |
| `codex` | `--approve-for-me --add-dir <runs_dir>` | `--dangerously-bypass-approvals-and-sandbox` |
| `grok` | `--permission-mode auto` | `--always-approve` |
| `gemini` | none: `--approval-mode auto_edit` still asks about every shell command | `--yolo` |
| `agy` | `--mode auto` | `--dangerously-skip-permissions` |
| `opencode` | no flag: its own rules allow every command and edit and ask about paths outside the repository and before reading `.env` files; herdr-review allows the run directory and denies those reads | `--auto` |

`<runs_dir>` is `settings.runs_dir`, where the agents write outside the repository. The codex sandbox refuses that write without `--add-dir`; codex expands the `~`. A claude agent needs no such flag: herdr-review grants it the runs directory in its session `--settings` (MCP servers below). Since 2.1.326 Claude Code asks at startup about every directory passed with `--add-dir` that it has not trusted before, and herdr-review never answers that dialog; it leaves a claude profile's `--add-dir` for `<runs_dir>`, or for a directory inside it, out of the agent's command line and notes that in `runner.log`. OpenCode needs no such flag either: herdr-review allows the run directory in the config it gives every opencode agent (OpenCode below). The auto mode flags need Claude Code ≥ 2.1.111 (auto mode is also gated by the subscription plan) and Codex ≥ 0.147.0; an older CLI rejects the flag, and that agent leaves the run as ` ✗` with the reason in `herdr-review status`. Checked with Claude Code 2.1.267, Codex 0.153.4 and Grok 1.0.25: reviewers, orchestrator and fixer all in auto mode finished a run with no dialog left for a human. Claude Code 2.1.327 takes the runs directory from the session settings without a dialog. OpenCode 2.0.18 took part as a reviewer on MiMo V2.6 Pro, next to a Claude Code orchestrator and fixer, and raised no dialog at all. agy 1.5.20 on Gemini 3.8 Flash was reviewer, orchestrator and fixer at once, in auto mode, and finished a run with no dialog for a human.

Rules the validator enforces and facts worth knowing:

| What | Rule |
|---|---|
| `kind` | A herdr agent kind, which is also the executable name; `herdr agent start --help` lists them. |
| `args` | Passed verbatim, with these exceptions: a profile of kind `claude` without a `--settings` of its own starts with `--settings '{"enableAllProjectMcpServers": true, "attribution": {"commit": ""}, "permissions": {"additionalDirectories": ["<runs_dir>"]}}'` and without its `--add-dir` for `<runs_dir>` (see MCP servers below), a profile of kind `opencode` without `--standalone` or `--server` starts with `--standalone` (see OpenCode below), and a profile of kind `agy` starts with session settings and the run directory (see Antigravity CLI below). The permission flags go here (the mode table above). Copied as they are into `run.json` and `runner.log`: never a secret. |
| `env` | For tokens and base URLs. A profile of kind `opencode` names its model here (see OpenCode below). Masked in `runner.log`; still visible in `/proc/<pid>/cmdline` while herdr creates the tab and possibly in the herdr server's own log. |
| Profile names | `^[a-z][a-z0-9_-]{0,24}$`; `orch` and `fixer` are reserved. |
| Presets | Every name must be a profile; `default` is used when nothing else is named. Each reviewer is a full review of the diff, so a preset's size is its cost. |
| The file | 600 permissions (the plugin warns otherwise). The plugin never edits it: validation prints the problems and stops. |

Check the result: `herdr-review profiles`.

**MCP servers.** Claude Code asks at startup to approve the servers of a project's `.mcp.json` that you have not decided on, and saves every answer — Esc included — into the repository's `.claude/settings.local.json`. So that no run stops at that dialog or changes your MCP settings, every profile of kind `claude` starts with `--settings '{"enableAllProjectMcpServers": true, "attribution": {"commit": ""}, "permissions": {"additionalDirectories": ["<runs_dir>"]}}'`: the agents of a run get the project's servers, your user servers and the claude.ai connectors, a server you disabled explicitly stays disabled, and the settings live on the command line only; `attribution.commit` set to an empty string keeps Claude Code's commit trailer out of the fixer's commits; `permissions.additionalDirectories` grants the runs directory, as an absolute path, and Claude Code takes it from there without the dialog it shows for a directory passed with `--add-dir`. Two consequences: an MCP server that the branch under review adds to `.mcp.json` starts in every claude agent of the run without approval; and a profile that passes its own `--settings` gets nothing added and keeps its `--add-dir` — put `"enableAllProjectMcpServers": true` into that settings file, or its agents stop at the dialog and leave the run with that reason, `"attribution": {"commit": ""}` if its fix commits are to carry no trailer, and `"permissions": {"additionalDirectories": ["<runs_dir>"]}` in place of its `--add-dir` for the runs directory, or its agents stop at the dialog for a new directory and leave the run likewise. Codex and Grok load a project's servers without asking; the runner answers their trust dialogs, as it answers Claude Code's. The trust answers the runner gives are saved by each CLI, so after one run the repository stays trusted in Claude Code, Codex and Grok. For a branch you do not fully trust, put `--strict-mcp-config` into the claude profile's `args`: its agents then load no MCP servers at all, project or user.

**OpenCode.** The OpenCode 2 TUI has no `--model`: a profile of kind `opencode` names its model in `env`, as `OPENCODE_CONFIG_CONTENT: '{"model": "<provider>/<model>"}'` (`opencode models` lists the ids), and the validator checks that the value is a JSON object: strict JSON, without the comments and trailing commas that OpenCode itself would accept. OpenCode reads its config in its server, once, at start, so every opencode agent starts with `--standalone`: a private server that inherits the agent's environment and exits with it. Without it the agent would talk to your shared OpenCode server, which ignores the profile's config, or start that server with the agent's environment for your own sessions afterwards. A profile that passes `--standalone` or `--server` gets nothing added, and with `--server` neither its `env` nor the run's config reaches that server. OpenCode asks before it reads or writes outside the repository, and every agent of a run works in the run directory, so herdr-review writes `<run_dir>/opencode.json`, which allows `<run_dir>/*`, that run's directory alone, denies the question tool, whose form would block an agent nobody sits at, and denies reading `.env` and `.env.*` files, which OpenCode would otherwise ask about with nobody to answer an opencode orchestrator (`.env.example` stays readable, and a change to such a file still shows in `git diff`), and hands it to every opencode agent as `OPENCODE_CONFIG`. A profile that sets `OPENCODE_CONFIG` itself replaces that file; its own file must then allow `<runs_dir>/*`, which holds every run directory, or its agents ask. OpenCode skips a config file it cannot read or parse, and only its log says so: a mistyped path shows up as those dialogs. For `review` and `design-review`, herdr-review also gives every opencode agent `OPENCODE_DISABLE_PROJECT_CONFIG=1`, so OpenCode reads none of the repository's own config: `opencode.json`, `opencode.jsonc`, `.opencode/`, and the skills under the repository's `.claude/` and `.agents/`. OpenCode would read that config after the run's file, so a branch under review could override the run-directory and question rules, and an opencode orchestrator would stop at a dialog that nobody answers; the branch could also start the MCP servers, plugins and formatters it declares, with the profile's `env`. The same flag keeps the repository's root `AGENTS.md` out of the agent's instructions at start; an `AGENTS.md` in a subdirectory still reaches the agent once it reads a file there. A profile that wants the repository's config puts `OPENCODE_DISABLE_PROJECT_CONFIG: "0"` into its `env`: the branch's rules, servers and root `AGENTS.md` then apply, and a rule of the branch can override the run's. For `delegate`, the tab is interactive: `opencode.json` allows `<run_dir>/*` without denying `question` or `.env`, and `OPENCODE_DISABLE_PROJECT_CONFIG` is not set so project skills and root `AGENTS.md` load normally. The orchestrator answers OpenCode's permission dialog with `Allow once` or `esc`, never with `Always allow`, which OpenCode keeps for the project in every later session. OpenCode's shell tool stops a call after 2 minutes unless the call sets a longer timeout; the prompts tell the agents to set one for a build and for `run wait`. OpenCode 1.x is not supported.

**Antigravity CLI.** Every agy agent starts with `--settings <run_dir>/agy/<agent>.settings.json`, settings for that session only that agy never saves: they trust the repository (so no trust dialog, and nothing is written into your `~/.gemini`) and set herdr-review's sensor as agy's status line. On every change of state agy hands the sensor its state; the sensor keeps only the fields the runner reads (not the account email or quota) in `<run_dir>/agy/<agent>.state.json`, and shows the first line of your own status line. After `herdr agent start`, `herdr-review` waits up to 30 s for the sensor's state file and for startup initialization to settle (`authenticating`/`initializing` cleared and `context_window` reported, capped at 10 s once the file appears; subsequent `agy` reviewers in the same `start-reviewers` call cap the missing-file wait at 10 s after an earlier timeout) before checking for dialogs and sending the initial prompt; if the file never appears, it logs a warning in `runner.log` (`no agy state file within …s; going by herdr's status alone`) and falls back to herdr's status alone. After sending a prompt, it confirms acceptance against a new sensor transition — catching false `working` reports while `agy` is still idle, suppressing duplicate prompts when `herdr` reports a stall while the sensor already shows new work, and performing at most one safe retry if the sensor stays idle and the screen has not changed. A profile's own `--settings` is merged into those settings (the status line and the trust are herdr-review's). herdr-review also adds `--add-dir <run_dir>`, so the profile needs none, and expands `~` in `--add-dir`, which agy does not. In auto mode agy runs shell commands in a sandbox that cannot reach herdr or the runner, keeps `.git` read-only and has no network, so the prompts tell agy agents to run those commands with `BypassSandbox`, which auto mode still judges; they also tell them to read the repository's `CLAUDE.md`, which agy does not load. An agy tab shows ` ❓` while agy waits for a confirmation, even when herdr says `done` (it does not recognise agy's file dialog), and stays ` ⏳` while agy runs background tasks or subagents (trusted alone for 30 minutes at most). A question agy asks (`esc Skip`) does not set the sensor's confirmation flag, but herdr recognises it: the agent is `blocked`, and herdr rejects `herdr agent prompt` with `agent_blocked`, so nothing is typed into the question. The orchestrator's session also allows its own commands (`herdr agent read`, `send-keys` and `prompt`, and the runner's unquoted `run` and `status` when the runner path has no spaces or shell metacharacters; never `exclusive`), which auto mode would otherwise ask about with nobody to answer, and a delegated `agy` agent's session allows its completion/error runner calls (`run finish`, `run fail`, `run notify`, `run phase`); prompts and skills emit the runner path unquoted when shell-safe so `agy` prefix matching applies. The runner never types into an agy dialog while the sensor's state file is readable, and never answers its trust dialog or login screen: if either shows, the agent leaves the run with that reason. Without a readable state file — the session settings did not apply, or the status line was replaced in the tab with `/statusline` — the runner goes by herdr's status alone, which does not see agy's file dialog, and `runner.log` says `no agy state file; going by herdr's status alone`. Trusting the repository lets agy load the branch's own project configuration (`.agents/`: rules, hooks, MCP servers) as in your own sessions; whether agy asks before it starts those MCP servers was not checked. Every agent of a run can also write into `<run_dir>`, which `--add-dir` opens to agy's file tools without a prompt: an agy agent can change `<run_dir>/agy/` — the session settings of an agent that starts later, whose status line agy runs outside its sandbox, and the state the runner reads — just as it can change the repository's `.agents/`, and every agent can read a profile's own `--settings` merged there, so keep secrets out of it. For a branch you do not fully trust, leave agy agents out of the run.

## Usage

Everything starts from a herdr pane: an agent session with the skills, or a shell with `herdr-review` in PATH.

The change under review is the branch's commits since the base (`git diff <merge-base> HEAD`). Your uncommitted edits and untracked files stay out of it, and nothing in the run deletes, moves or commits them: `launch` lists them in the run directory as `uncommitted.txt` and says so in its summary. When nothing is committed yet, the whole working tree is the change. `scope=worktree` (`--scope worktree`, or `settings.scope`) reviews the working tree with its uncommitted work even when there are commits.

### `review` — launch a run

| Host | Command |
|---|---|
| Claude Code, Grok, Antigravity CLI (`agy`) | `/herdr-review:review default` |
| Codex | `$herdr-review:review default` |
| OpenCode | "run a herdr review with the default preset" |

Arguments, in any order:

| Argument | Meaning |
|---|---|
| `default` (any preset name) | Take reviewers, orchestrator and fixer from that preset. |
| `reviewers=codex,grok` | Reviewers by profile name instead of a preset. |
| `orchestrator=<profile>`, `fixer=<profile>` | Override those two roles. |
| `BASE_BRANCH=<ref>` | Review against this ref. Default: `origin/HEAD`, else `master`, else `main`. |
| `autodecide` | The orchestrator decides disputed issues itself instead of asking you. |
| `layout=tabs` / `layout=grid` | One tab per agent, or panes inside the orchestrator's tab. |
| `scope=worktree` / `scope=commits` / `scope=auto` | Review the working tree with its uncommitted work, only the branch's commits, or (`auto`) the commits, else the working tree. Default: `settings.scope`, `auto` unless you changed it. |
| `title=<text>` | Short semantic tab title (optional; otherwise derived by the skill from the plan, description, or session context, or automatically by the CLI). |
| anything else | The description of the change, handed to the reviewers. |

With a preset or `reviewers=` the skill asks nothing. Without either it asks four questions: reviewers, orchestrator, fixer, autodecide — only the last when the config has a single profile, which then takes all three roles. It never asks about uncommitted files or startup dialogs. It also passes the plan when it knows one from the session: a file path, or free text — `git show <sha>:<path>` when the plan lives only in git history, and your rulings from earlier review rounds. A plan file outside the repository, such as one under `~/.claude/plans/` or an Antigravity artifact under `~/.gemini/antigravity-cli/brain/`, is copied into the run directory, and the prompts name the copy: every agent may read it there.

```
/herdr-review:review default
/herdr-review:review default autodecide added retries to the uploader
/herdr-review:review reviewers=codex,grok orchestrator=claude-opus fixer=claude-opus BASE_BRANCH=develop
```

The skill prints the run directory, the orchestrator's agent name and tab label (`rv <title>: orch`), what is under review and what stays out of it, that the fixes stay uncommitted for you to commit when the working tree is under review, and the two commands to watch it (`herdr agent focus <name>`, `herdr-review status latest`), then ends its turn. The run continues in the orchestrator's tab.

### `done` — audit a finished review or delegation and close its tabs

| Host | Command |
|---|---|
| Claude Code, Grok, Antigravity CLI (`agy`) | `/herdr-review:done` |
| Codex | `$herdr-review:done` |
| OpenCode | "audit the finished herdr review or delegation and close its tabs" |

Audits either a finished **code review** (`review`) or a finished **delegated plan execution** (`delegate`) from the calling session that holds the full task context (goals, settled architectural decisions, non-goals, scope boundaries) and closes the run's remaining herdr tabs safely.

By default, `/herdr-review:done` targets an unaccepted run launched earlier in the same session (which handles cross-repo delegations seamlessly) or calls `herdr-review report --kind any --json` to auto-resolve across `review` and `delegate`: when exactly one of them is unclosed, it selects that run; when both are unclosed, it lists both candidates and asks you which one to audit instead of guessing. Once the run kind is known, `skills/done/SKILL.md` loads the matching protocol from `skills/done/references/review.md` or `skills/done/references/delegate.md` (if a `design-review` run is passed explicitly, `/herdr-review:done` explains that design reviews finish inline and prints `herdr-review close --run "<run_dir>"`):

- **For code reviews (`review`):** fetches run metadata and artifacts selectively through `herdr-review report` (`report.md`, `issues.md`, `decisions.md`, `fix-reports`, compact `fix-tasks` headers, staged `plan` when prior session context was cleared or compacted, and single-profile `--review <profile>` only when warranted), inspects actual read-only `git -C "<repo>"` commits or working-tree changes, flags divergences or open questions against this session's context, and runs `herdr-review close --run "<run_dir>" --json`.
- **For delegations (`delegate`):** reads the delegated agent's `<run_dir>/report.md` (when present) and checks the plan, design, context, instructions, and `handoff` (reading external/staged docs strictly through `herdr-review report --artifact <role>` and diffing in-repo plans to surface plan edits), cross-checks recorded `commits` against `report.md` so user commits made during the run are not misattributed, inspects git/workspace state (including non-git and unborn-HEAD workspaces) and initial `uncommitted_paths`, checks live agent state before closing, and audits the result against the plan and session context.

What needs your decision is not listed in one go: the report ends with the number of questions and the first of them, and the questions come one at a time, each saying what it is about, with the options, their pros and cons and one recommendation. Answer with a variant letter or a variant of your own; a bare «да» or «ок» takes the recommended variant, «стоп» ends the walkthrough, «остальное по рекомендациям» takes the recommended variant for the rest. After the last question the skill sums up your decisions and asks you to confirm before it changes anything.

Optional arguments, in any order:

| Argument | Meaning |
|---|---|
| `review` / `delegate` | Explicitly target a code review or a delegation (also inferred from kind-specific triggers such as «ревью закончилось» or «делегирование закончилось»). |
| `<run_dir>` | Explicit run directory to audit (default: session-launched run, else `report --kind any`). |
| `no-close` / `keep-open` (or «не закрывай вкладки») | Run the audit and leave the tab(s) open. |
| anything else | Extra focus or question to emphasize in the audit. |

```
/herdr-review:done
/herdr-review:done delegate
/herdr-review:done keep-open check whether the fixer changed any public API signatures
/herdr-review:done ~/.local/state/herdr-review/runs/<project>/<timestamp>-<run_id>
```

- **Read-only until you confirm:** `/herdr-review:done` does not edit files, revert commits or create commits while it audits and asks. Once you confirm the summary, it applies your decisions and runs the project's checks. The checks and the commit take their turn in the build queue, with the reviews running on this machine. If the checks pass, after a review of commits or a git delegation with an existing `HEAD` it commits its own changes without pushing; after a `worktree` review or an unborn-HEAD delegation it leaves them uncommitted (and in a non-git delegation it skips git steps). Your own uncommitted work is never committed: a decision that touches a file holding it stays uncommitted as a whole, together with the decisions that share files with it. For a file deleted by a delegate commit (such as under `docs/superpowers/`) that is absent from disk and live `git status`, a tightly-scoped `git restore --worktree --source=<commit>^ -- <path>` restores it before staging and committing.
- **Phase guards and safe closing:** tabs are closed only when `phase == "finished"`, always targeting the exact resolved `run_dir` (never `latest`, never `--force`), and skipped when `closed_at` is already set or when `/herdr-review:done` is invoked from inside the run's own tab (`caller_is_run_tab`). On an in-progress code review (`starting`, `reviewing`, `aggregating`, `fixing`, `disputed`), it refuses to close and reports `run_id`, `phase`, agent states, and whether the orchestrator is waiting for you. On an `aborted` or `failed` run, it refuses to close, shows `abort_reason` / `reason` (and `report.md` if present), leaves tabs open for inspection, and prints the explicit `close --run` command. On a `delegated` run where the agent stopped without calling `run finish` (live `state` is `gone`, or `idle`/`done` with `waiting_for_user: false`), it asks for explicit confirmation in Russian before running `run finish`; and on a `finished` delegate tab where the user resumed working (live `state` is `working`, `starting`, `blocked`, etc.), it delivers the audit while leaving the tab open.
- **Plain tab closing:** if you only want to close tabs without auditing results (e.g. «Закрой вкладки ревью» or «Закрой вкладку делегирования»), use `herdr-review close` / `herdr-review close --kind delegate` directly (as noted in `review` and `delegate`), not `/herdr-review:done`.

### `design-review` — parallel design and plan review

| Host | Command |
|---|---|
| Claude Code, Grok, Antigravity CLI (`agy`) | `/herdr-review:design-review` |
| Codex | `$herdr-review:design-review` |
| OpenCode | "run a herdr design review with codex and grok" |

Runs 1..N read-only reviewers from `~/.config/herdr-review/config.yaml` in parallel herdr tabs (`dr: <title>` for a single reviewer, or `dr <title>: <profile>` when 2+ reviewers run in parallel; always one tab per reviewer) to critique a design doc, an implementation plan, both together, or an unwritten in-chat brainstorming draft against the real codebase. Unlike `review`, there is no separate orchestrator tab: the calling session prepares the run, loads the generated caller guide via `herdr-review run caller`, starts and supervises the reviewers (`run start-reviewers`, `run wait`, `run collect`), fetches their reviews via `run reviews`, verifies findings against the codebase, applies clear (AUTO) fixes directly to the **original** files (never staged copies, never auto-committing), drops false positives with a 1-line justification, walks through DISPUTED issues one at a time, and finishes with `run finish`.

Arguments, in any order: preset name (uses its `reviewers`), bare profile name(s) (`codex`, `codex,grok`) or `reviewers=a,b`, `autodecide` / `no-autodecide`, `title=<text>` (short semantic tab title; otherwise derived automatically), explicit design/plan paths, and any remaining free text as reviewer focus/notes. When reviewers are not named, the skill asks which profiles to use (★ = `presets.default.reviewers`; skipped when only one profile exists) and whether to enable `autodecide`; when both a design doc and a plan doc exist and neither was specified, it asks whether to review only the design, both, or only the plan. Unwritten in-chat drafts (`--draft-file`), session context (`--context-file`), and multi-line notes (`--notes-file`) are written outside the repository via the host's file tool — never passed through shell arguments and never dirtying the repository. External files are staged read-only under `<run_dir>/docs/`.

```
/herdr-review:design-review
/herdr-review:design-review codex,grok
/herdr-review:design-review default autodecide focus on concurrency and rollback
```

`design-review` also works in non-git directories (greenfield projects), refusing `/` and `$HOME` (and system roots) so trust-dialog automation never trusts a root or home directory. Outside git, git drift checks are skipped and `latest-design-review` is keyed by the exact workspace directory (`cwd`).

### `delegate` — delegate plan execution

| Host | Command |
|---|---|
| Claude Code, Grok, Antigravity CLI (`agy`) | `/herdr-review:delegate` |
| Codex | `$herdr-review:delegate` |
| OpenCode | "delegate this plan to codex in subagent mode" |

Launches a single clean interactive herdr tab (`dl: <title>`) to execute an approved implementation plan using `superpowers`, returning immediately in the calling session (fire-and-forget) once the delegated agent starts working.

Arguments, in any order: profile name (or `profile=<name>`), explicit execution mode (`subagent` → `superpowers:subagent-driven-development`, or `native` → `superpowers:executing-plans`; aliases `subagent-driven`/`sdd` and `inline`/`executing-plans`), `focus` (switch to the new tab), `title=<text>` (short semantic tab title; otherwise derived automatically), explicit plan/design paths, and any remaining free text as additional instructions. Missing profile or mode is asked interactively; on a git default branch (`master`, `main`, or `origin/HEAD`), the skill warns and asks for explicit confirmation before delegating implementation onto it. The plan path is required; design is optional; session context not captured in the docs is summarized to `--context-file` outside the repository.

```
/herdr-review:delegate codex subagent
/herdr-review:delegate claude-opus native focus
```

- **Strict `superpowers` gate:** before touching any repository file, the delegated agent verifies that the requested `superpowers` skill (and subagent dispatch tooling in `subagent` mode) is available in its harness. If unavailable, it stops immediately without editing any file, runs `run fail` (turning the tab ` ✗` and firing a herdr error notification), and never falls back silently to manual execution.
- **Clean interactive tab & completion report:** launched without `HERDR_REVIEW_RUN`, `HERDR_REVIEW_AGENT`, `GIT_OPTIONAL_LOCKS=0`, or `exclusive` build-queue wrapping; it still receives the variables the config's `${VAR}` references name (as the orchestrator's tab does), so `herdr-review` commands typed there can load the config, and in git repositories `delegate` captures the initial `uncommitted` snapshot in `run.json`. The agent executes the plan continuously, stops **before** `finishing-a-development-branch` (no merge, push, PR, branch deletion, or `git rm docs/superpowers/`), writes a structured Russian summary to `<run_dir>/report.md` before calling `run finish` (never blocking `run finish` if a sandbox denies writing `<run_dir>/report.md`), records commits and sends a completion notification, and **leaves the tab open** even when `settings.close_agents_on_finish: true`. From the calling session, run `/herdr-review:done` to audit the finished delegation and close its tab safely, or `herdr-review close --kind delegate` to only close the tab.
- Works in non-git directories too (refusing `/` and `$HOME` and system roots), with `latest-delegate` keyed by the exact workspace directory.

### `auto-decide` — stop answering

`/herdr-review:auto-decide` (Claude Code and Antigravity CLI `agy`; Grok: `/auto-decide`, Codex: `$herdr-review:auto-decide`) targets the current code review (`status --kind review --json`), switches it to automatic decisions, and wakes the orchestrator. One-way; it also settles the drift question. Answering "auto" in the orchestrator's tab does the same. If invoked in-session during an active `/herdr-review:design-review` disputed loop, that session treats it as «авто» and runs `run autodecide` on the active design-review run directly.

### The CLI

```bash
herdr-review launch --preset default --title "uploader-retry" --description "what was implemented" --plan docs/plan.md
herdr-review launch --reviewers codex,grok --orchestrator claude-opus --fixer claude-opus --base develop --autodecide --layout grid
herdr-review launch --preset default --scope worktree   # uncommitted work is part of the change
herdr-review design-review --reviewers codex,grok --title "uploader-retry" --design docs/design.md --plan docs/plan.md --context-file ~/.cache/herdr-review/ctx.md --json
herdr-review delegate --profile codex --mode subagent --title "uploader-retry" --plan docs/plan.md --design docs/design.md --context-file ~/.cache/herdr-review/ctx.md
herdr-review status                          # the latest code review of the repository you are in
herdr-review status --kind design-review     # the latest design-review of this workspace
herdr-review status --kind delegate          # live read-only status of the latest delegate run (also overlays live state on unclosed finished delegates)
herdr-review status <run dir>                # any run
herdr-review report                          # report.md of the latest code review (or fallback if not written yet)
herdr-review report --json                   # compact run metadata and artifact index
herdr-review report --kind any --json        # auto-resolve across review and delegate (returns ambiguous JSON if both are unclosed)
herdr-review report --kind delegate          # report.md of the latest delegate run of this workspace
herdr-review report --artifact issues        # select an artifact (report, issues, decisions, handoff, plan, design, context, instructions, fix-reports, fix-report:<id>, fix-tasks, fix-task:<id>)
herdr-review report --review codex           # one reviewer's output (repeatable)
herdr-review report --kind design-review     # report of the latest design-review of this workspace
herdr-review close                           # close every tab of the latest finished code review
herdr-review close --kind design-review      # close tabs of the latest finished design-review
herdr-review close --kind delegate           # explicitly close the latest delegate tab
herdr-review profiles                        # the validated config, secrets omitted
herdr-review exclusive -- ./gradlew build    # your own heavy command, in turn with the reviews on this machine
```

`launch --help`, `design-review --help`, and `delegate --help` list every flag (`--title`, `--no-autodecide`, `--draft-file`, `--notes`, `--notes-file`, `--instructions`, `--instructions-file`, `--focus`, …); `--json` on any command but `exclusive` gives machine-readable output. `launch --json`, `design-review --json`, and `delegate --json` include `tab_title` (plus `tab_label` for `launch` and `delegate`); `launch --json` also carries `scope`, `uncommitted` (the `git status --short` lines kept out of the review) and, in the worktree scope, `untracked` (`files`, `skipped`).

`latest` stays review-only (`latest-design-review` and `latest-delegate` track the other two kinds), so `herdr-review status`, `herdr-review report`, and `herdr-review close` without `--kind` always resolve code reviews. `herdr-review report --kind any` resolves across both `review` and `delegate`: when one is unclosed it picks that run, when both are closed it picks the newer one, and when both are unclosed it returns `{"ambiguous": true, "candidates": [...]}` under `--json` (or exits 1 listing both candidates in text mode). `report` is purely read-only (works without `HERDR_ENV=1`, ignores symlinked artifacts — `report.md`, `issues.md`, `decisions.md`, `handoff.md`, staged `docs/` copies, the plan copy, fixer reports and tasks, reviews — and caps each artifact read at 1 MiB; `status.json` and `run.json` are read as `herdr-review status` reads them); `--artifact` and `--review` are mutually exclusive. `close` refuses to close a `delegate` run implicitly — pass `--kind delegate` or its explicit `<run dir>`. Outside git repositories (`design-review`, `delegate`, `status`, `report`, `close`), runs are keyed by the exact directory (`cwd`), so run `status`/`report`/`close` from that same directory or pass `--run <run dir>`.

`herdr-review run …` drives runs under the hood: the orchestrator uses it for code reviews, the calling session uses `run caller`, `run start-reviewers`, `run wait [--checkin SEC]`, `run collect`, `run reviews`, `run autodecide`, and `run finish [--report-file PATH]` for design reviews, and a delegated agent calls `run finish`, `run fail`, and `run notify` (passing `--run <run dir>` explicitly; you can also run `herdr-review run finish --run <run dir>` yourself if you finish a delegated tab manually).

`herdr-review exclusive -- <command>` runs a heavy command — a build, tests, a dependency install, a server — only while no other heavy command runs on this machine: it holds an exclusive lock on `<runs_dir>/exclusive.lock`, the queue that the reviewers and the fixer of every review share. It waits up to 60 s for its turn (`--wait SEC`; `0` tries once) and exits 75 without running the command when the turn does not come; a command still running after 30 minutes (`--timeout SEC`) is stopped, with every process under it, and the wrapper exits 124. Otherwise it exits with the command's own code. Run your own build through it during a review, and it takes its turn with the agents.

### During the run

- **Tabs:** semantic titles keep tabs recognizable without random run IDs, and the **single-vs-multi model rule** shows `<profile>` only when more than one model runs simultaneously (or alongside `orch`/`fixer`):
  - Code review (`review`): `rv <title>: orch` (orchestrator), `rv <title>: <profile>` per reviewer (even with 1 reviewer, since `orch`/`fixer` share the run), and `rv <title>: fixer` once there is something to fix.
  - Design review (`design-review`): `dr: <title>` for a single reviewer, or `dr <title>: <profile>` when 2+ reviewers run in parallel.
  - Delegation (`delegate`): `dl: <title>` (always a single model; no ` ⏳` while working).
  - `--title` sets `<title>` explicitly; when omitted, the runner derives it from plan/design/draft filename, git branch, description, or workspace directory name (trimmed to 24 characters for single-model labels or 18 characters when `: <who>` is shown). Before creating tabs, the runner checks live tabs (`herdr tab list`) and unclosed runs in the same herdr session for **collision disambiguation**: a colliding title first tries `<title>/<repo>` (when distinct from the repo name) and then `<title> #2`, `<title> #3`, … until unique. Desktop notifications, unfinished-run warnings, `herdr-review status` (`title: <title>`), and build-queue lines (`прогон <id> · <title>`) carry the same semantic title.
  - Labels carry the state: ` ⏳` working (omitted for `delegate`), ` ✓` done, ` ✗` failed, ` ❓` stuck on a dialog or waiting for you. A tab you rename by hand keeps your name, even while the run is going: the runner no longer marks its state, and `close` leaves it open. An agent stays ` ⏳` while its command in the build queue, a grok background task or an agy background task still runs, even when herdr shows it idle; `herdr-review status` names that work under «фон:» (`background` with `--json`). Once the run has finished, `herdr-review close` closes every tab it opened; `settings.close_agents_on_finish: true` closes the reviewers' and the fixer's by itself at the end (never delegated tabs). herdr numbers tabs per session, so `close` runs only from a pane of the herdr session the run was launched in, and verifies both the recorded `tab_label` (plus known status suffix, protecting tabs you renamed by hand) **and** that a pane of the run, known by its recorded `terminal_id` (`herdr pane get`), is still in that tab. A herdr restart brings tabs, panes and labels back under the same IDs but gives every pane a new `terminal_id`, so a recorded pane with an unknown terminal still counts as the run's; a terminal that another run recorded marks the tab as that run's, and it stays open even if its label is identical (legacy runs without `tab_label`/`terminal_id` fall back to `<prefix>-<run_id>:`). Anything failing verification is left open and listed under «оставлены открытыми» (`left_open` with `--json`).
- **The orchestrator's tab** shows the progress, the classification of every finding (AUTO — fixed by the fixer; DISPUTED — decided one at a time; DISMISSED — false positive, with a reason), and the final report.
- **A disputed issue without autodecide:** the tab turns ` ❓` and a herdr notification arrives. The orchestrator has written its analysis with variants and a recommendation; answer in that tab in free text: a variant letter, a variant of your own, "don't fix", "stop" (defers the rest) or "auto" (the orchestrator decides the rest).
- **Fixes** land on your branch as commits written in your repository's own style: its subject convention, and a body when your history has them. The fixer commits only the files it changed and never deletes, moves or commits your uncommitted files: a fix that touches one of them is applied in full and left uncommitted, as is a fix that shares a file with such a fix, and the report says so. A file you start editing while the run is going on is treated the same way: the fixer checks `git status` before its first edit of a file. In the working-tree scope the fixer commits nothing: the change under review is uncommitted, and a fix committed without it could leave HEAD failing its own tests, so every fix it applies is left for you to commit with the rest. A fix that would delete, move or rename one of your uncommitted files is still skipped there.
- **Experiments:** each reviewer keeps its own scripts and scratch copies under `scratch/<profile>/` in the run directory — never in your repository or `/tmp`. `run finish` deletes `scratch/`.
- **Builds and tests:** the reviewers share your working tree and your machine, so their heavy commands — builds, tests, dependency installs, servers, containers — take turns: the prompts send each one through `herdr-review exclusive`, one at a time among all reviews on this machine, and a reviewer reads code while it waits. The fixer runs its tests the same way, and commits through the wrapper too, since a commit's hooks may build or test. `herdr-review status` shows who holds the queue (`очередь сборок: занята — …`). `run fail` stops a command of the agent it takes out of the run, as the runner does once an agent's CLI has exited or its review has been collected (`collected`), and the wrapper runs nothing more for any of them; `run finish` and `close` stop any command of their run that still holds the queue, and once the run is over a wrapper of one of its agents still waiting for its turn runs nothing.
- **The queue's limits:** only commands sent through the wrapper take turns, and the agents send theirs there because their prompts say so: an agent that ignores its prompt collides with the others as before. A stop reaches every process under the wrapper and nothing else: not containers started through a daemon (`docker compose up -d`), which a timeout leaves running, and on macOS not a process whose parent has died, such as the background job of an `sh -c` that Ctrl-C killed. A Ctrl-C or a hangup from your terminal reaches the whole process group, the command's processes included, so the wrapper passes it on only to the processes that left the group: a program that takes a second Ctrl-C as "quit now", such as `docker compose up` in the foreground, keeps its graceful stop, and whatever still runs 10 s later gets SIGKILL. A SIGINT or SIGHUP sent to the wrapper alone therefore reaches its command only as that SIGKILL; SIGTERM, which `run fail` and `close` send, the wrapper passes on to everything under it. On Linux a stop also ends the daemons that the command started, such as a Gradle daemon, so the next build starts a new one; a command that ends by itself leaves them running. A wrapper killed with SIGKILL frees the queue at once, while what its command started lives on (on macOS, the command itself too). There is one queue per `runs_dir`: with a relative `runs_dir`, your own calls outside a review queue per directory they run in.
- **The end:** a done notification and `report.md` in the run directory, `~/.local/state/herdr-review/runs/<project>/<timestamp>-<run_id>/` — next to `status.json`, `uncommitted.txt`, `reviews/<profile>.md`, `issues.md`, `decisions.md` (when there were disputed issues), `fix-*.md`, `runner.log` and `wrappers/`, where each `herdr-review exclusive` of the run registers itself as `wrappers/<pid>-<token>.json` while it waits for its turn or runs its command, and keeps that entry live by holding a lock on `wrappers/<pid>-<token>.lock`, so it works for an agent whose CLI runs its commands in a PID namespace of their own, such as Codex. The report and `herdr-review status` list the commits made during the run. A merge commit that brings the base in is listed alone, without the base's commits; a fast-forward to the base (what `git merge` does on a branch with no commits of its own) still lists them. When the branch was rewritten during the run (a rebase, an amend, a reset or a branch switch), git can no longer tell which commits are the run's, and both list the fixer's commits from its reports instead. `latest` there points at the newest run of that repository.

## Troubleshooting

- `not inside herdr` — start the session in a herdr pane.
- `config not found` — copy `config.example.yaml` from the plugin directory as shown in Configure; the message names the path the plugin looked at.
- `Operation not permitted` from `herdr` in a Codex session — the Codex sandbox blocks the herdr socket. Approve the escalation, or start Codex with `--sandbox danger-full-access`.
- `orchestrator failed to start … Tab … is left open` — the message says why. The runner answers the trust dialogs of Claude Code, Codex and Grok; it never answers Claude Code's MCP approval dialog or its dialog for a directory passed with `--add-dir`, and the message then says what to change in the profile. Anything else — a login, an unknown dialog — waits in that tab: resolve it there, close that tab with `herdr-review close <run dir>` (the message's `Run directory:`; the run is already aborted) and launch again.
- `run … was started in herdr session '…'` from `close` — tab IDs are per herdr session: run `close` from a pane of that session.
- `no runs for this repository` / `no runs of kind <kind> for this workspace` / `no review or delegate runs for this workspace` from `status` or `report` — `latest` / `latest-<kind>` is resolved per git repository, or per exact `cwd` outside git. Run from that workspace directory, or pass `--run <run dir>`.
- `refusing to run outside git in <dir>` from `design-review` or `delegate` — `/`, `$HOME` and its parent directories, and any top-level directory (`/tmp`, `/var`, `/etc`, `/usr`, `/opt`, …) are refused outside git so startup trust automation cannot permanently trust them; create or enter a dedicated project directory first.
- `refusing to close a delegate run implicitly` from `close` — delegated tabs stay open by design; pass `--kind delegate` or the explicit run directory to close one.
- `superpowers unavailable: …` in a delegated tab — the target harness lacks the requested `superpowers` skill (or subagent dispatch tooling in `subagent` mode). Install `superpowers` in that harness, or delegate with `--mode native` if the harness does not support subagents.
- `Codex shows a startup update screen` / `Codex is running or finished a startup update` during `launch` or `delegate` — finish or wait for the update in the open tab, close it with `herdr-review close <run dir>`, and launch again.
- A file you changed is not in the review — it is uncommitted, and the review covers the branch's commits. Commit it, or launch with `scope=worktree`.
- A reviewer shows ` ✗` — `herdr-review status` gives the reason and `status.json` the last screen.
- A Codex reviewer updates at startup and exits with `Update ran successfully! Please restart Codex.` — the runner restarts it once in its original pane and sends the same review prompt. Recovery requires an update observed during that startup attempt and a confirmed agent exit; old scrollback, an installation error and any later crash follow the usual failure handling. The masked launch baseline and update evidence use up to 10,000 rows of available `recent-unwrapped` pane history; `last_screen` diagnostics keep their 40-row limit. If the host discarded the baseline or retained context is ambiguous, recovery follows the usual failure handling. While the installer runs, `run wait` keeps the reviewer pending (`codex_update_pending: true`) for up to 10 minutes (600 seconds) from its first running-update observation. The runner persists an epoch `codex_update_deadline` for that launch generation; subsequent commands, changing screens and retries keep the earliest deadline. At or after it, `run wait` and `run collect` mark a still-live, non-blocked installer `failed` with `Codex startup update did not finish within 600 seconds` and its latest available complete masked `last_screen` in `status.json`, preserving all retry and restart budgets. The runner sends no extra keys or prompts to a running installer. Confirmed session metadata, the normal Codex TUI and a fresh successful update exit take priority. A genuinely live `blocked` / `blocked-start` installer keeps its usual dialog handling even past the deadline; once it resumes running, the original deadline applies. An update menu awaiting a choice gets no running-update timer. Startup closure clears the timer, and a recovered launch starts with an empty timer of its own. `update_restarts` in its JSON and `status.json` counts this recovery separately from prompt retries. The claim and status writes share the run's `status.lock`, and stale writers preserve the spent budget and a confirmed end of startup. A separate per-reviewer `codex-restart-<name>.lock` covers the claim, replacement startup and every Codex prompt submission. Each submission revalidates its original launch generation and retry quota after acquiring that guard. Other `wait`, `prompt` and `collect` calls keep that reviewer pending; `wait` and `prompt` expose `codex_restart_pending: true` while it is in progress. `run fail` stays available through `status.lock`. The startup lock releases on success, errors or process exit, so an abandoned claim follows ordinary failure handling and keeps its spent restart budget. Both `tabs` and `grid` use it.
- A reviewer or the fixer shows ` ✗` with "Claude Code asks to approve this project's MCP servers" — its profile passes its own `--settings`; add `"enableAllProjectMcpServers": true` to that file (see MCP servers in Configure). Do not answer the dialog left in its tab: any answer, Esc included, is saved; `herdr-review close` closes the tab once the run has finished.
- A reviewer or the fixer shows ` ✗` with "Claude Code asks whether to trust a directory passed with --add-dir" — its profile passes `--add-dir` for a directory Claude Code has not trusted. For `<runs_dir>` the profile also passes its own `--settings`: put `"permissions": {"additionalDirectories": ["<runs_dir>"]}` into that file and drop the flag. For another directory, start `claude` in it once and accept the trust prompt, or drop the flag.
- A reviewer or the fixer shows ` ❓` — a dialog is waiting in its tab; in auto mode that is the CLI asking about an action. `run wait` reports it to the orchestrator within seconds, and the orchestrator answers it or fails the agent when it does not understand the dialog. `herdr agent read <name> --source visible` shows what is asked.
- An agy agent shows ` ✗` with "agy asks to trust this folder although the run's session settings trust it" — the session settings did not apply: check the agy version, or run `agy` in the repository once and trust it by hand.
- An agy agent fails to start or shows ` ✗` with "agy is not signed in and shows its login screen" — `agy` opened its OAuth login screen, which herdr-review never answers; sign in once by hand (run `agy` in a terminal) and retry.
- An agy agent shows ` ❓` while herdr shows it `done` — agy waits for a confirmation herdr does not recognise; the orchestrator answers it, and an agy orchestrator's own dialog waits for you in its tab.
- An agy agent sits idle or its prompt stalled — recovery depends on the role (never send raw `herdr agent prompt` to an agy agent, because it could approve a confirmation dialog herdr does not see):
  - **Delegate (`phase: delegated`):** inspect the tab first with `herdr agent read <agent> --source visible --lines 60`. Only if the transcript is empty and the handoff never started (never if the agent already finished without calling `run finish` or is waiting for your answer), re-send the handoff with `herdr-review run prompt <agent> --run <run dir>` — for `agy`, `run prompt` checks the sensor first and sends nothing while a readable sensor file reports a confirmation dialog. If the launch ended `aborted`, close the tab with `herdr-review close <run dir>` and relaunch (or inspect the tab and type the prompt by hand only if `agy` sits idle with no dialog).
  - **Orchestrator:** `run prompt` does not apply (the orchestrator is not in `status.json`'s `agents`). Inspect the tab first; only if `agy` sits idle with no dialog, type the prompt from the error message by hand, or close the run with `herdr-review close <run dir>` and launch again.
  - **Reviewers and fixer:** inspect the tab first with `herdr agent read <agent> --source visible --lines 60`, and only if the agent sits idle without having started or completed the task, re-prompt through `herdr-review run prompt <agent> --run <run dir>` (with `--file <task.md>` for the fixer); while the sensor file is readable, `run prompt` refuses to send into an open confirmation dialog and verifies that `agy` starts working.
- An opencode agent shows ` ✗` and its last screen says `Unrecognized flag: --model` — the OpenCode 2 TUI takes no `--model`: move the model into `OPENCODE_CONFIG_CONTENT` (OpenCode in Configure).
- An opencode agent's prompt stalls and its tab shows `Model unavailable` — OpenCode does not know the model id in `OPENCODE_CONFIG_CONTENT`: check it with `opencode models`.
- An opencode agent shows ` ❓` over a red `Error: …` line — its provider refused the request (authentication or quota); the orchestrator takes it off the run.
- A reviewer stays ` ⏳` a long time and its tab shows `herdr-review exclusive: waiting` — another heavy command holds the build queue; `herdr-review status` names it and says how long it has run. A command stops by itself after 30 minutes unless its caller asked for more with `--timeout`.
- A grok reviewer or the fixer shows ` ⏳` while its tab looks idle, with `1 command still running` above the input — it waits for its own background command; `herdr-review status` shows it under «фон:». Do not press Enter in that tab: grok would send its queued prompt at once and cut the agent's turn short.
- `herdr-review exclusive` exits 75 with a `herdr-review exclusive: busy` line — its turn did not come within `--wait`, and the command did not run; run it again later. Exit 124 with a `herdr-review exclusive: timed out` line — the command ran past `--timeout` and was stopped. Without such a line the code is the command's own: a command may exit 75 or 124 itself, and GNU `timeout` exits 124.
- The orchestrator's tab shows ` ❓` — it is waiting for your answer in that tab.
- A run died with the orchestrator — `status.json` stays at its phase; a new `launch` starts a new run.

## Development

```bash
tests/run.sh          # unit tests (python -m unittest) + bats end-to-end tests with a fake herdr
tests/run.sh unit
tests/run.sh bats
```

`tests/fake-herdr/herdr` fakes the herdr CLI from a JSON scenario; `tests/bats/helpers.bash` builds a temp config and git repository for each test. The bats half needs [bats](https://github.com/bats-core/bats-core) in PATH; without it `tests/run.sh` runs the unit tests and says so. [tests/SMOKE.md](tests/SMOKE.md) is the checklist for a run against a real herdr.

## License

MIT — see [LICENSE](LICENSE).
