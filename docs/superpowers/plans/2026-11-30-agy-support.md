# agy (Antigravity CLI) Agents Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `kind: agy` works as reviewer, orchestrator and fixer, in agy's auto mode, like a claude agent.

**Architecture:** Each agy agent gets a session settings file (`--settings`) that trusts the repository and installs a
sensor as agy's status line; the sensor stores agy's state in `<run_dir>/agy/<agent>.state.json`. The runner reads it
to mark an agent `blocked` or keep it `working`, and never types into an agy dialog. Prompts send the commands agy's
sandbox blocks outside it; the orchestrator learns agy's dialogs.

**Tech Stack:** Python ≥ 3.11 standard library (PyYAML as before), unittest, bats with the fake herdr; agy 1.5.20,
herdr 0.9.5.

**Spec:** `docs/superpowers/specs/2026-11-30-agy-support-design.md`

## Global Constraints

- Nothing is ever written under `~/.gemini/`.
- `<run_dir>/agy/` is mode 0700, its files 0600.
- Session settings: `trustedWorkspaces` and `statusLine: {"type": "command", "command": …}`; no `stack_with_default`.
- State file keys: `agent_state`, `confirm`, `tasks`, `pending_input`, `subagents`, `at`, `seq`. Nothing else of
  agy's payload is stored (it holds the account email and quota).
- The sensor runs without PyYAML, prints at most one line, stops a chained status line after 2 s, always exits 0.
- Confirmation reason: `agy waits for a confirmation`. Background texts start `agy: `.
- agy's busy signal uses `SCREEN_BUSY_LIMIT_SEC` (1800) and `BUSY_GRACE_SEC` (30), as grok's status line does.
- Other kinds behave as before: existing tests change only where a task says so.
- Commit subjects like the history (`feat:`, `fix:`, `test:`, `docs:`); no trailers.
- Tests: `tests/run.sh` (unit + bats); one module: `python3 -m unittest tests.unit.test_agy -v`.

## Review Focus

- Spaces in the repository, run directory or runner path: the status line command and the arguments still work
  (Task 2).
- The user's agy `settings.json` missing, broken, or without a command status line: launch goes on, no chain (Task 2).
- A chained status line whose child keeps stdout open past the timeout: the sensor still returns (Task 1).
- A secret inside a profile's `--settings`: never in `run.json`, the prompts or the herdr command line (Tasks 2, 3).
- After an agy dialog is answered, the agent keeps no `agy waits for a confirmation` reason (Task 5).

---

## File Structure

| File | Responsibility |
|---|---|
| `herdr_review/sensor.py` (new) | The status line process: state from the payload, ordered write, chain |
| `herdr_review/agy.py` (new) | Per-agent settings and arguments; reading the state; the busy text |
| `bin/herdr-review` | Dispatches `sensor` before the PyYAML check |
| `herdr_review/launch.py` | Preflight of agy profiles, settings per agy agent, orchestrator prompt gate, prompt blocks |
| `herdr_review/dialogs.py` | agy's trust dialog, never answered |
| `herdr_review/runner.py` | Confirmation → blocked, busy signal, prompt guards, `autodecide` flag |
| `herdr_review/scope.py` | `kind_rules`; the fixer skeletons carry them |
| `prompts/agy.md`, `prompts/agy-orchestrator.md` (new) | agy's rules |
| `prompts/{reviewer,fixer-auto,fixer-decision,orchestrator}.md` | `{KIND_RULES}`, agy dialog rules |
| `skills/auto-decide/SKILL.md` | No prompt into an agy dialog |
| `config.example.yaml`, `README.md`, `tests/SMOKE.md`, `CHANGELOG.md` | Documentation |

---

### Task 1: The sensor

**Files:**
- Create: `herdr_review/sensor.py`
- Modify: `bin/herdr-review` (`run()`)
- Test: `tests/unit/test_sensor.py` (new), `tests/unit/test_entrypoint.py`

**Interfaces:**
- Produces:
  - `CHAIN_TIMEOUT_SEC = 2.0`
  - `state_from_payload(text: str) -> dict | None` — keys `agent_state` (str or None), `confirm` (bool), `tasks`,
    `pending_input`, `subagents` (non-negative ints)
  - `write_state(path: Path, state: dict, seq: int) -> None`
  - `main(argv: list[str], stdin=None, stdout=None, chain_timeout: float = CHAIN_TIMEOUT_SEC) -> int` — `argv` is
    `[STATE_PATH]` or `[STATE_PATH, "--chain", COMMAND]`
  - CLI: `herdr-review sensor STATE_PATH [--chain COMMAND]`

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/test_sensor.py
import io
import json
import stat
import tempfile
import time
import unittest
from pathlib import Path

from herdr_review import sensor

PAYLOAD = {"agent_state": "tool_use", "tool_confirmation_pending": True, "task_count": 2, "pending_input_count": 1,
           "subagents": [{"status": "running"}, {"status": "done"}], "email": "someone@example.com",
           "plan_tier": "Pro", "quota": {"gemini-5h": {"remaining_fraction": 0.1}}}
IDLE = {"agent_state": "idle", "confirm": False, "tasks": 0, "pending_input": 0, "subagents": 0}


class SensorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "agy" / "hr-rv.state.json"

    def run_sensor(self, payload, *extra, **kw):
        out = io.StringIO()
        text = payload if isinstance(payload, str) else json.dumps(payload)
        code = sensor.main([str(self.state), *extra], stdin=io.StringIO(text), stdout=out, **kw)
        return code, out.getvalue()

    def stored(self) -> dict:
        return json.loads(self.state.read_text())

    def test_only_the_state_fields_are_stored(self):
        self.assertEqual(self.run_sensor(PAYLOAD), (0, ""))
        data = self.stored()
        self.assertEqual(set(data), {"agent_state", "confirm", "tasks", "pending_input", "subagents", "at", "seq"})
        self.assertEqual({k: data[k] for k in IDLE},
                         {"agent_state": "tool_use", "confirm": True, "tasks": 2, "pending_input": 1, "subagents": 1})
        self.assertNotIn("someone@example.com", self.state.read_text())
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.state.parent.stat().st_mode), 0o700)

    def test_absent_and_odd_fields_count_as_nothing(self):
        self.run_sensor({"agent_state": 5, "tool_confirmation_pending": "yes", "task_count": "3",
                         "pending_input_count": -1, "subagents": {"status": "running"}})
        data = self.stored()
        self.assertEqual([data[k] for k in IDLE], [None, False, 0, 0, 0])

    def test_input_that_is_not_a_json_object_changes_nothing(self):
        self.run_sensor(PAYLOAD)
        before = self.state.read_text()
        for junk in ("", "not json", "[1, 2]", '"s"'):
            self.assertEqual(self.run_sensor(junk)[0], 0)
        self.assertEqual(self.state.read_text(), before)

    def test_an_older_run_never_overwrites_a_newer_state(self):
        sensor.write_state(self.state, IDLE, seq=200)
        sensor.write_state(self.state, {**IDLE, "agent_state": "working"}, seq=100)
        self.assertEqual(self.stored()["agent_state"], "idle")

    def test_the_chained_status_line_gets_the_payload_and_only_its_first_line_shows(self):
        self.assertEqual(self.run_sensor(PAYLOAD, "--chain", "cat")[1], json.dumps(PAYLOAD) + "\n")
        self.assertEqual(self.run_sensor(PAYLOAD, "--chain", "cat >/dev/null; echo; echo first; echo second")[1], "first\n")

    def test_a_chain_that_hangs_or_fails_prints_nothing_and_the_state_is_written(self):
        start = time.monotonic()
        # `; true` keeps sleep a child of the shell, holding the pipe after the shell is gone
        self.assertEqual(self.run_sensor(PAYLOAD, "--chain", "sleep 30; true", chain_timeout=0.2), (0, ""))
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(self.run_sensor(PAYLOAD, "--chain", "echo x; exit 3"), (0, ""))
        self.assertEqual(self.run_sensor(PAYLOAD, "--chain", "printf '\\377\\n'")[0], 0)
        self.assertTrue(self.stored()["confirm"])


if __name__ == "__main__":
    unittest.main()
```

Add to `EntryPointTest` in `tests/unit/test_entrypoint.py` (also `import json`, `import tempfile`, `from pathlib import Path`):

```python
    def test_the_sensor_runs_without_pyyaml(self):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "a.state.json"
            with mock.patch.object(sys, "argv", ["herdr-review", "sensor", str(state)]), \
                    mock.patch.dict(sys.modules, {"yaml": None}), \
                    mock.patch.object(sys, "stdin", io.StringIO('{"agent_state": "idle"}')):
                self.assertEqual(self.entry.run(), 0)
            self.assertEqual(json.loads(state.read_text())["agent_state"], "idle")
```

- [ ] **Step 2: Run them to see them fail**

Run: `python3 -m unittest tests.unit.test_sensor tests.unit.test_entrypoint -v`
Expected: errors, `cannot import name 'sensor'`; the entry point test fails.

- [ ] **Step 3: Implement `herdr_review/sensor.py` and the dispatch**

Standard library only (agy runs it several times a second). `write_state`: `path.parent.mkdir(mode=0o700,
parents=True, exist_ok=True)`, an exclusive `flock` on `<path>.lock`, skip when the stored `seq` is greater, then a
per-process temporary file (0600) and `os.replace`; `at` is `datetime.now(timezone.utc).isoformat(timespec="seconds")`.
`main` takes `seq = time.monotonic_ns()` before reading stdin, writes the state before it runs the chain, and swallows
every error. The chain runs as `["sh", "-c", COMMAND]` with the payload on stdin and `start_new_session=True`; on
timeout kill its process group (`os.killpg`) before collecting. A non-zero exit prints nothing; otherwise print the
first line that is not blank, decoded with `errors="replace"`.

In `bin/herdr-review`, at the top of `run()`: when `sys.argv[1:2] == ["sensor"]`, put `ROOT` on `sys.path` and return
`herdr_review.sensor.main(sys.argv[2:])`.

- [ ] **Step 4: Run the tests**

Run: `python3 -m unittest tests.unit.test_sensor tests.unit.test_entrypoint -v`
Expected: OK.

- [ ] **Step 5: Commit**

```bash
git add herdr_review/sensor.py bin/herdr-review tests/unit/test_sensor.py tests/unit/test_entrypoint.py
git commit -m "feat: the sensor, agy's status line that keeps its state for the runner"
```

---

### Task 2: agy's settings, arguments and state

**Files:**
- Create: `herdr_review/agy.py`
- Test: `tests/unit/test_agy.py` (new)

**Interfaces:**
- Consumes: the `sensor` command of Task 1.
- Produces:
  - `class AgyError(ValueError)`
  - `agy_dir(run_dir) -> Path`, `settings_path(run_dir, agent) -> Path`, `state_path(run_dir, agent) -> Path`
    (`<run_dir>/agy/<agent>.settings.json`, `.state.json`)
  - `split_settings(args: list[str]) -> tuple[str | None, list[str]]` — the last `--settings` value (both forms) and
    the args without any; `AgyError` for a trailing `--settings`
  - `load_settings(value: str | None, repo: Path, home: Path) -> dict` — `{}` for None; inline JSON when it starts with
    `{`, else a file (`~` from `home`, relative to `repo`); `AgyError` when unreadable or not an object, the message
    without the file's content
  - `expand_paths(args: list[str], home: Path) -> list[str]` — `~` expanded in `--add-dir` values, both forms
  - `user_status_line(home: Path) -> str | None` — `statusLine.command` of `<home>/.gemini/antigravity-cli/settings.json`
    when its `type` is `"command"` and the command is a non-empty string; None on any problem
  - `sensor_command(runner: Path | str, state: Path, chain: str | None) -> str` — `shlex.join([runner, "sensor",
    state] + ["--chain", chain])`
  - `session_settings(repo: Path, base: dict, command: str) -> dict` — `base` with `trustedWorkspaces` the union of its
    own, `str(repo)` and `os.path.realpath(repo)`, and `statusLine` replaced
  - `prepare(run_dir: Path, repo: Path, runner: Path | str, agent: str, args: list[str], home: Path) -> list[str]` —
    writes the settings file (chain: the base's status line, else the user's) and returns
    `["--settings", <path>, "--add-dir", <run_dir>, *expanded rest]`
  - `read_state(run_dir: Path, agent: str) -> dict | None` — None when missing, unreadable or not an object
  - `busy_line(state: dict) -> str | None` — `agy: N background task(s)`, `N subagent(s)`, `N queued prompt(s)` joined
    by `, `; else `agy: <agent_state>` for a state other than `idle`; else None

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/test_agy.py
import json
import shlex
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from herdr_review import agy


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.home = root / "home"
        (self.home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        self.repo = root / "my repo"
        self.repo.mkdir()
        self.run_dir = root / "runs dir" / "r1"
        self.runner = root / "plugin dir" / "herdr-review"

    def prepare(self, args=(), repo=None):
        out = agy.prepare(self.run_dir, repo or self.repo, self.runner, "hr-rv", list(args), self.home)
        return out, json.loads(agy.settings_path(self.run_dir, "hr-rv").read_text())

    def command_words(self, settings: dict) -> list[str]:
        return shlex.split(settings["statusLine"]["command"])

    def test_prepare_writes_the_session_settings_and_returns_the_arguments(self):
        args, settings = self.prepare(["--model", "gemini-4-neon-high", "--mode", "auto", "--add-dir", "~/extra"])
        path = self.run_dir / "agy" / "hr-rv.settings.json"
        self.assertEqual(args, ["--settings", str(path), "--add-dir", str(self.run_dir), "--model", "gemini-4-neon-high",
                                "--mode", "auto", "--add-dir", str(self.home / "extra")])
        self.assertEqual(set(settings), {"trustedWorkspaces", "statusLine"})
        self.assertEqual(settings["trustedWorkspaces"], [str(self.repo)])
        self.assertEqual(settings["statusLine"]["type"], "command")
        self.assertEqual(self.command_words(settings),
                         [str(self.runner), "sensor", str(self.run_dir / "agy" / "hr-rv.state.json")])
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_a_symlinked_repository_is_trusted_by_both_paths(self):
        link = self.repo.parent / "link"
        link.symlink_to(self.repo)
        self.assertEqual(self.prepare(repo=link)[1]["trustedWorkspaces"], [str(link), str(self.repo)])

    def test_the_chain_is_the_users_status_line_which_is_left_as_it_was(self):
        user = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        user.write_text(json.dumps({"statusLine": {"type": "command", "command": "~/line.sh"}}))
        before = user.read_text()
        self.assertEqual(self.command_words(self.prepare()[1])[-2:], ["--chain", "~/line.sh"])
        self.assertEqual(user.read_text(), before)

    def test_a_missing_or_broken_user_status_line_means_no_chain(self):
        user = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        for content in (None, "{", "[]", '{"statusLine": "x"}', '{"statusLine": {"type": "off", "command": "x"}}',
                        '{"statusLine": {"type": "command", "command": ""}}'):
            with self.subTest(content=content):
                if content is not None:
                    user.write_text(content)
                self.assertEqual(len(self.command_words(self.prepare()[1])), 3)

    def test_the_profiles_settings_are_merged_inline_or_from_a_file(self):
        base = {"permissions": {"allow": ["command(git)"]}, "trustedWorkspaces": ["/other"],
                "statusLine": {"type": "command", "command": "mine.sh"}}
        (self.repo / "rel.json").write_text(json.dumps(base))
        for given in (["--settings", json.dumps(base)], [f"--settings={self.repo / 'rel.json'}"],
                      ["--settings", "rel.json"]):
            with self.subTest(given=given):
                args, settings = self.prepare([*given, "--mode", "auto"])
                self.assertEqual(args.count("--settings"), 1)
                self.assertFalse([a for a in args if a.startswith("--settings=")])
                self.assertEqual(args[-2:], ["--mode", "auto"])
                self.assertEqual(settings["permissions"], base["permissions"])
                self.assertEqual(settings["trustedWorkspaces"], ["/other", str(self.repo)])
                self.assertEqual(self.command_words(settings)[-2:], ["--chain", "mine.sh"])

    def test_the_last_settings_wins(self):
        settings = self.prepare(["--settings", '{"a": 1}', "--settings", '{"b": 2}'])[1]
        self.assertEqual((settings.get("a"), settings.get("b")), (None, 2))

    def test_settings_that_cannot_be_used_are_an_error(self):
        (self.repo / "list.json").write_text("[1]")
        for value in ("nope.json", "list.json", "{broken"):
            with self.subTest(value=value), self.assertRaises(agy.AgyError):
                self.prepare(["--settings", value])
        with self.assertRaises(agy.AgyError):
            agy.split_settings(["--settings"])

    def test_a_secret_in_the_profiles_settings_stays_out_of_the_arguments(self):
        args, _ = self.prepare(["--settings", '{"env": {"API_KEY": "s3cret-value"}}'])
        self.assertNotIn("s3cret-value", " ".join(args))

    def test_the_status_line_command_survives_spaces_and_quotes(self):
        self.runner.parent.mkdir()
        self.runner.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$(dirname "$0")/argv"\n')
        self.runner.chmod(0o755)
        state = self.run_dir / "agy" / "s.state.json"
        subprocess.run(["sh", "-c", agy.sensor_command(self.runner, state, "echo 'a b'")], check=True)
        self.assertEqual((self.runner.parent / "argv").read_text().splitlines(),
                         ["sensor", str(state), "--chain", "echo 'a b'"])


class StateTest(unittest.TestCase):
    def test_a_missing_or_unusable_state_file_is_no_state(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(agy.read_state(Path(d), "a"))
            path = agy.state_path(Path(d), "a")
            path.parent.mkdir()
            for content in ("", "[]", "{"):
                path.write_text(content)
                self.assertIsNone(agy.read_state(Path(d), "a"))
            path.write_text('{"confirm": true}')
            self.assertEqual(agy.read_state(Path(d), "a"), {"confirm": True})

    def test_the_busy_line_names_what_agy_waits_for(self):
        cases = (
            ({"tasks": 1}, "agy: 1 background task"),
            ({"tasks": 2, "agent_state": "idle"}, "agy: 2 background tasks"),
            ({"tasks": 1, "subagents": 1}, "agy: 1 background task, 1 subagent"),
            ({"pending_input": 2}, "agy: 2 queued prompts"),
            ({"agent_state": "tool_use"}, "agy: tool_use"),
            ({"agent_state": "idle"}, None),
            ({}, None),
        )
        for state, line in cases:
            with self.subTest(state=state):
                self.assertEqual(agy.busy_line(state), line)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run them to see them fail**

Run: `python3 -m unittest tests.unit.test_agy -v`
Expected: `cannot import name 'agy'`.

- [ ] **Step 3: Implement `herdr_review/agy.py` per the interfaces above**

Module docstring: what a run does for agy agents. Create the settings file with mode 0600 and the directory with 0700.

- [ ] **Step 4: Run the tests**

Run: `python3 -m unittest tests.unit.test_agy -v`
Expected: OK.

- [ ] **Step 5: Check against a live agy, with no model calls**

Needs herdr (`HERDR_ENV=1`) and agy; no prompt is sent, so no quota is used. If either is missing, report and skip.

```bash
SP=<scratchpad>/agy-check; mkdir -p "$SP/agy check/repo" && git -C "$SP/agy check/repo" init -q
sha256sum ~/.gemini/antigravity-cli/settings.json > "$SP/user-settings.sha"
python3 - "$SP/agy check" > "$SP/args" <<'PY'
import sys
from pathlib import Path
from herdr_review import RUNNER_PATH, agy
base = Path(sys.argv[1])
print("\n".join(agy.prepare(base / "run", base / "repo", RUNNER_PATH, "agycheck", [], Path.home())))
PY
herdr tab create --workspace "$HERDR_WORKSPACE_ID" --cwd "$SP/agy check/repo" --label agy-check --no-focus   # note the tab and pane ids
mapfile -t ARGS < "$SP/args"; herdr agent start agycheck --kind agy --pane <pane> -- "${ARGS[@]}"
cat "$SP/agy check/run/agy/agycheck.state.json"
herdr agent read agycheck --source visible --lines 30
herdr tab close <tab>; sha256sum -c "$SP/user-settings.sha"; rm -rf "$SP"
```

Expected: `agent start` succeeds (no trust dialog); the state file holds `"agent_state": "idle"`; the tab's bottom line
is the user's status line (when one is configured); the user's `settings.json` is unchanged. If the state file never
appears, agy does not run the command through a shell as the design assumes: stop and report to the owner.

- [ ] **Step 6: Commit**

```bash
git add herdr_review/agy.py tests/unit/test_agy.py
git commit -m "feat: session settings, arguments and state of agy agents"
```

---

### Task 3: launch gives agy agents their settings

**Files:**
- Modify: `herdr_review/launch.py`
- Test: `tests/unit/test_launch.py`

**Interfaces:**
- Consumes: `agy.split_settings`, `agy.load_settings`, `agy.prepare`, `agy.read_state`, `agy.AgyError` (Task 2).
- Produces: `run.json` specs of kind `agy` carry the final arguments; `<run_dir>/agy/<agent>.settings.json` exists
  for every agy agent, the fixer included, before any agent starts.

- [ ] **Step 1: Write the failing tests** (methods of `LaunchTest`)

```python
    def use_agy(self, reviewers=("agy-rv", "codex"), orchestrator="claude-opus", fixer="claude-opus", args=None):
        """self.cfg with two agy profiles, `agy-rv` and `agy-orch`, next to the usual ones."""
        args = ["--model", "gemini-4-neon-high", "--mode", "auto"] if args is None else args
        raw = {"profiles": {**RAW["profiles"], "agy-rv": {"kind": "agy", "args": args},
                            "agy-orch": {"kind": "agy", "args": args}},
               "presets": {"default": {"reviewers": list(reviewers), "orchestrator": orchestrator, "fixer": fixer}},
               "settings": {"checkin_sec": 7}}
        self.cfg = parse_config(raw, {})
        self.cfg.settings.runs_dir = self.root / "runs"

    def launch_agy(self, run_id="hrtest"):
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        return launch(LaunchOptions(), self.cfg, self.herdr, {**ENV, "HOME": str(home)}, self.repo, self.runner,
                      which=which_ok, run_id=run_id)

    def test_agy_agents_get_session_settings_and_the_run_directory(self):
        self.use_agy(orchestrator="agy-orch", fixer="agy-orch")
        run_dir = Path(self.launch_agy()["run_dir"])
        run_json = json.loads((run_dir / "run.json").read_text())
        for spec in (run_json["reviewers"][0], run_json["orchestrator"], run_json["fixer"]):
            settings = run_dir / "agy" / f"{spec['name']}.settings.json"
            self.assertEqual(spec["args"], ["--settings", str(settings), "--add-dir", str(run_dir),
                                            "--model", "gemini-4-neon-high", "--mode", "auto"])
            self.assertTrue(settings.is_file())
        self.assertEqual(run_json["reviewers"][1]["args"], ["-m", "gpt-5.5"])
        self.assertEqual(self.herdr.calls_named("agent_start")[0][4], run_json["orchestrator"]["args"])
        settings = json.loads((run_dir / "agy" / "hrtest-orch.settings.json").read_text())
        self.assertIn(str(self.repo.resolve()), settings["trustedWorkspaces"])

    def test_unusable_agy_settings_stop_the_launch_before_the_run_directory(self):
        self.use_agy(args=["--settings", "missing.json"])
        with self.assertRaisesRegex(LaunchError, "profile 'agy-rv'"):
            self.launch_agy()
        self.assertFalse((self.root / "runs").exists())

    def test_a_secret_in_an_agy_profiles_settings_stays_out_of_the_run_record(self):
        self.use_agy(orchestrator="agy-orch", args=["--settings", '{"env": {"API_KEY": "s3cret-value-123"}}'])
        run_dir = Path(self.launch_agy()["run_dir"])
        for f in ("run.json", "runner.log", "orchestrator.md"):
            self.assertNotIn("s3cret-value-123", (run_dir / f).read_text())
        self.assertNotIn("s3cret-value-123", str(self.herdr.calls))

    def confirm_when(self, method: str):
        """agy writes a confirmation into the orchestrator's state, as its sensor would, when herdr's <method> is called."""
        seen: dict = {}
        start, prompt = self.herdr.agent_start, self.herdr.agent_prompt

        def confirm(name):
            (seen["dir"] / f"{name}.state.json").write_text('{"confirm": true}')

        def agent_start(name, kind, pane, args, timeout_ms=300000):
            seen["dir"] = Path(args[args.index("--settings") + 1]).parent
            if method == "agent_start":
                confirm(name)
            return start(name, kind, pane, args, timeout_ms)

        def agent_prompt(name, text, until=None, timeout_ms=None):
            if method == "agent_prompt":
                confirm(name)
                self.herdr.prompt_errors[name] = ("agent_prompt_stalled", "stalled")
            return prompt(name, text, until, timeout_ms)

        self.herdr.agent_start, self.herdr.agent_prompt = agent_start, agent_prompt

    def test_an_agy_orchestrator_that_waits_for_a_confirmation_gets_no_prompt(self):
        self.use_agy(reviewers=("codex",), orchestrator="agy-orch", fixer="codex")
        self.confirm_when("agent_start")
        with self.assertRaisesRegex(LaunchError, "no prompt was sent"):
            self.launch_agy()
        self.assertEqual(self.herdr.calls_named("agent_prompt"), [])

    def test_a_confirmation_after_a_stalled_prompt_stops_the_retry(self):
        self.use_agy(reviewers=("codex",), orchestrator="agy-orch", fixer="codex")
        self.confirm_when("agent_prompt")
        with self.assertRaisesRegex(LaunchError, "no prompt was sent"):
            self.launch_agy()
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)
```

- [ ] **Step 2: Run them to see them fail**

Run: `python3 -m unittest tests.unit.test_launch -v`
Expected: the five new tests fail (arguments unchanged, no `LaunchError`).

- [ ] **Step 3: Implement in `launch.py`**

- `home = Path(environ.get("HOME") or Path.home())`.
- Preflight, after `usable` is known: for every selected agy profile (`dict.fromkeys([*usable, orch_profile,
  fixer_profile])`), `agy.load_settings(agy.split_settings(p.args)[0], repo, home)`; `AgyError` →
  `LaunchError(f"profile '{pname}': {e}")`.
- After the specs exist and the run directory is made: for each spec of kind `agy` (reviewers, orchestrator, fixer),
  `spec["args"] = agy.prepare(run_dir, repo, runner_path, spec["name"], cfg.profiles[spec["profile"]].args, home)`,
  before `run.json` is written.
- Before the orchestrator's prompt and before its retry: when the orchestrator is agy and `agy.read_state(run_dir,
  name)` has `confirm` true, raise `LaunchError(f"orchestrator '{orch_profile}' waits for a confirmation in tab
  {tab_id}; no prompt was sent. Answer it there or close the tab, then launch again.\nRun directory: {run_dir}")`.

- [ ] **Step 4: Run the tests**

Run: `python3 -m unittest tests.unit.test_launch -v`
Expected: OK.

- [ ] **Step 5: Commit**

```bash
git add herdr_review/launch.py tests/unit/test_launch.py
git commit -m "feat: launch gives agy agents their session settings"
```

---

### Task 4: agy's trust dialog is never answered

**Files:**
- Modify: `herdr_review/dialogs.py`
- Test: `tests/unit/test_dialogs.py`

**Interfaces:**
- Produces: `AGY_TRUST_REFUSAL: str`; `recognize()` returns `("agy-trust", None)`; both `mcp_check` and
  `resolve_startup_dialog` return it as their `refusal`.

- [ ] **Step 1: Write the failing tests** (import `AGY_TRUST_REFUSAL`; add the screen next to the other constants)

```python
AGY_TRUST_SCREEN = (
    "Accessing workspace:\n\n/home/u/app\n\nDo you trust the contents of this project?\n\n"
    "Antigravity CLI requires permission to read, edit, and execute files here.\n\n"
    "> Yes, I trust this folder\n  No, exit\n\n  ↑/↓ Navigate · enter Confirm\n"
)


class AgyTrustTest(unittest.TestCase):
    def test_agys_trust_dialog_is_agys_and_gets_no_key(self):
        self.assertEqual(recognize(AGY_TRUST_SCREEN), ("agy-trust", None))
        herdr = FakeHerdr()
        herdr.screens["a"] = AGY_TRUST_SCREEN
        out = resolve_startup_dialog(herdr, "a")
        self.assertEqual((out.resolved, out.refusal), (False, AGY_TRUST_REFUSAL))
        self.assertEqual(herdr.calls_named("agent_send_keys"), [])

    def test_agys_trust_dialog_after_a_start_herdr_called_ready_is_refused_too(self):
        herdr = FakeHerdr()
        herdr.screens["a"] = AGY_TRUST_SCREEN
        self.assertEqual(mcp_check(herdr, "a").refusal, AGY_TRUST_REFUSAL)
        self.assertIn("settings.json", AGY_TRUST_REFUSAL)
```

- [ ] **Step 2: Run them to see them fail**

Run: `python3 -m unittest tests.unit.test_dialogs -v`
Expected: `cannot import name 'AGY_TRUST_REFUSAL'`.

- [ ] **Step 3: Implement**

- `AGY_TRUST = re.compile(r"do you trust the contents of this project", re.IGNORECASE)`, tested in `recognize()`
  right after the MCP dialog, before Claude Code's (the screen holds "Yes, I trust this folder" too).
- `AGY_TRUST_REFUSAL = ("agy asks to trust this folder although the run's session settings trust it; herdr-review "
  "does not answer, since agy saves the answer into ~/.gemini/antigravity-cli/settings.json. Check the agy version, "
  "or trust the folder once by hand (run agy there).")`
- A mapping `{"claude-mcp": MCP_REFUSAL, "agy-trust": AGY_TRUST_REFUSAL}` used by both `mcp_check` and
  `resolve_startup_dialog`. Update the module and function docstrings.

- [ ] **Step 4: Run the tests**

Run: `python3 -m unittest tests.unit.test_dialogs tests.unit.test_launch tests.unit.test_runner_start -v`
Expected: OK.

- [ ] **Step 5: Commit**

```bash
git add herdr_review/dialogs.py tests/unit/test_dialogs.py
git commit -m "feat: agy's trust dialog is refused, never answered"
```

---

### Task 5: The runner reads agy's state

**Files:**
- Modify: `herdr_review/runner.py` (`_observe`, `_background_work`)
- Test: `tests/unit/test_runner_start.py` (RAW, helper), `tests/unit/test_runner_wait.py`

**Interfaces:**
- Consumes: `agy.read_state`, `agy.busy_line`.
- Produces: `AGY_CONFIRM_REASON = "agy waits for a confirmation"`; `Runner._agy_state(name) -> dict | None` (None for
  other kinds or without a file); `Runner._agy_confirms(name) -> bool`; test helper
  `write_agy_state(run_dir, agent, **fields)` in `tests/unit/test_runner_start.py`.

- [ ] **Step 1: Write the failing tests**

In `tests/unit/test_runner_start.py`: add `"agy": {"kind": "agy", "args": ["--mode", "auto"]},` to `RAW["profiles"]`,
`from herdr_review import agy` and:

```python
def write_agy_state(run_dir: Path, agent: str, **fields) -> None:
    """The state file as the sensor writes it: idle and nothing pending unless <fields> say otherwise."""
    path = agy.state_path(run_dir, agent)
    path.parent.mkdir(exist_ok=True)
    state = {"agent_state": "idle", "confirm": False, "tasks": 0, "pending_input": 0, "subagents": 0, **fields}
    path.write_text(json.dumps(state))
```

In `tests/unit/test_runner_wait.py` (import `write_agy_state`):

```python
class AgyWaitTest(RunnerBase):
    """herdr misses agy's file dialog and reports its background waits idle or done: the sensor's state decides."""

    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.run_dir = make_run(self.root, self.repo, reviewers=("claude-opus", "agy"), fixer="claude-opus")
        self.r = Runner(self.run_dir, herdr=self.herdr, poll_sec=5, clock=self.clock, sleep=self.clock.sleep,
                        wall_clock=lambda: 1000.0 + self.clock.t)
        self.r.start_reviewers()
        self.n = "hrtest-agy"

    def agent(self, out) -> dict:
        return out["agents"][self.n]

    def log(self) -> str:
        return (self.run_dir / "runner.log").read_text()

    def test_a_confirmation_blocks_whatever_herdr_reports(self):
        write_agy_state(self.run_dir, self.n, agent_state="tool_use", confirm=True)
        self.herdr.agent_status[self.n] = ["done"]
        out = self.r.wait(agent=self.n)
        a = self.agent(out)
        self.assertEqual((out["reason"], a["state"], a["reason"], a["background"]),
                         ("state_change", "blocked", "agy waits for a confirmation", None))
        self.assertEqual(self.r.wait(agent=self.n)["reason"], "blocked")
        self.assertEqual(self.herdr.tab_labels["w1:t3"], "rv-hrtest: agy ❓")

    def test_a_confirmation_blocks_under_idle_and_unknown_too(self):
        write_agy_state(self.run_dir, self.n, confirm=True)
        for live in ("idle", "unknown"):
            with self.subTest(live=live):
                self.r.status.set_agent_state(self.n, "working")
                self.herdr.agent_status[self.n] = [live]
                self.assertEqual(self.agent(self.r.wait(agent=self.n))["state"], "blocked")

    def test_an_answered_confirmation_lets_the_agent_go_on_and_leaves_no_reason(self):
        write_agy_state(self.run_dir, self.n, agent_state="tool_use", confirm=True)
        self.herdr.agent_status[self.n] = ["working"]          # herdr may even see a spinner above the dialog
        self.assertEqual(self.agent(self.r.wait(agent=self.n))["state"], "blocked")
        write_agy_state(self.run_dir, self.n, agent_state="working")
        a = self.agent(self.r.wait(agent=self.n))
        self.assertEqual((a["state"], a["reason"]), ("working", None))

    def test_agys_background_tasks_keep_it_working(self):
        write_agy_state(self.run_dir, self.n, tasks=2)
        self.herdr.agent_status[self.n] = ["done"]
        out = self.r.wait(agent=self.n)
        self.assertEqual((out["reason"], self.agent(out)["state"], self.agent(out)["background"]),
                         ("checkin", "working", "agy: 2 background tasks"))

    def test_a_turn_agy_has_not_finished_keeps_it_working(self):
        write_agy_state(self.run_dir, self.n, agent_state="tool_use")
        self.herdr.agent_status[self.n] = ["idle"]
        self.assertEqual(self.agent(self.r.wait(agent=self.n))["background"], "agy: tool_use")

    def test_an_idle_agy_without_tasks_goes_by_herdr(self):
        write_agy_state(self.run_dir, self.n)
        self.herdr.agent_status[self.n] = ["done"]
        out = self.r.wait(agent=self.n)
        self.assertEqual((out["reason"], self.agent(out)["state"], self.agent(out)["background"]),
                         ("state_change", "done", None))

    def test_without_a_state_file_herdr_judges_and_the_log_says_so_once(self):
        self.herdr.agent_status[self.n] = ["done"]
        self.assertEqual(self.agent(self.r.wait(agent=self.n))["state"], "done")
        self.r.wait(agent=self.n)
        self.assertEqual(self.log().count("hrtest-agy: no agy state file; going by herdr's status alone"), 1)

    def test_agys_signal_alone_counts_for_30_minutes(self):
        write_agy_state(self.run_dir, self.n, tasks=1)
        self.herdr.agent_status[self.n] = ["done"]
        out = self.r.wait(agent=self.n)
        while out["reason"] == "checkin":
            out = self.r.wait(agent=self.n)
        self.assertEqual(self.agent(out)["state"], "done")
        self.assertEqual(self.clock.t, SCREEN_BUSY_LIMIT_SEC + 5)
        self.assertEqual(self.log().count('hrtest-agy: agy has reported "agy: 1 background task" for 30 minutes'), 1)

    def test_the_grace_holds_after_agys_tasks_end(self):
        write_agy_state(self.run_dir, self.n, tasks=1)
        self.herdr.agent_status[self.n] = ["done"]
        self.assertEqual(self.r.wait(agent=self.n)["reason"], "checkin")
        write_agy_state(self.run_dir, self.n)
        start = self.clock.t
        out = self.r.wait(agent=self.n)
        self.assertEqual((out["reason"], self.agent(out)["state"]), ("state_change", "done"))
        self.assertEqual(self.clock.t - start, BUSY_GRACE_SEC)

    def test_a_confirmation_wins_over_a_live_wrapper(self):
        LiveWrappers(self).hold(register_wrapper(self.run_dir, self.n, 4242))
        write_agy_state(self.run_dir, self.n, confirm=True)
        self.herdr.agent_status[self.n] = ["done"]
        self.assertEqual(self.agent(self.r.wait(agent=self.n))["state"], "blocked")

    def test_a_blocked_start_agent_with_a_confirmation_stays_blocked_start(self):
        self.r.status.set_agent_state(self.n, "blocked-start")
        write_agy_state(self.run_dir, self.n, confirm=True)
        self.herdr.agent_status[self.n] = ["idle"]
        self.assertEqual(self.agent(self.r.wait(agent=self.n))["state"], "blocked-start")

    def test_another_kind_ignores_an_agy_state_file(self):
        write_agy_state(self.run_dir, "hrtest-claude-opus", confirm=True)
        self.herdr.agent_status["hrtest-claude-opus"] = ["done"]
        out = self.r.wait(agent="hrtest-claude-opus")
        self.assertEqual(out["agents"]["hrtest-claude-opus"]["state"], "done")
```

- [ ] **Step 2: Run them to see them fail**

Run: `python3 -m unittest tests.unit.test_runner_wait -v`
Expected: the new tests fail (states `done`, no `background`).

- [ ] **Step 3: Implement in `runner.py`**

In `_observe`, after the Codex handling, for agy:

```python
state = self._agy_state(name)
if a.get("kind") == "agy" and state is None and not a.get("agy_state_missing"):
    a["agy_state_missing"] = True      # said once per agent
    self.log(f"{name}: no agy state file; going by herdr's status alone")
    self.status.mark_agent(name, generation=generation)
    self.status.save()
confirms = bool(state and state.get("confirm") is True)
if confirms:
    new = "blocked-start" if current == "blocked-start" else "blocked"
else:
    new = "blocked-start" if (current == "blocked-start" and live == "blocked") else live
    if a.get("reason") == AGY_CONFIRM_REASON:      # set_agent_state keeps a reason it is not given
        a["reason"] = None
        self.status.mark_agent(name, generation=generation)
        self.status.save()
```

Background work is looked for only without a confirmation; a stretch already running is neither reset nor ended by one.
When a confirmation drops a `background`, log `f"{name}: {AGY_CONFIRM_REASON}; its background work is no longer
tracked"` instead of "its background work is over". Pass `reason=AGY_CONFIRM_REASON` to `_set_state` for the new
`blocked`.

In `_background_work`: for kind `agy` the signal is `agy.busy_line(state)` (an unreadable state, like an unreadable
grok screen, neither ends nor starts a stretch). Return the line as it is (grok's keeps its `grok: ` prefix); the
30-minute log reads `f'{name}: agy has reported "{line}" for 30 minutes without a build-queue command; going by herdr\'s
status'`, grok's stays word for word. Update the docstring and the comment above `SCREEN_BUSY_LIMIT_SEC`.

- [ ] **Step 4: Run the runner tests**

Run: `python3 -m unittest tests.unit.test_runner_wait tests.unit.test_runner_start tests.unit.test_runner_collect tests.unit.test_runner_close tests.unit.test_runner_codex_update tests.unit.test_runner_queue -v`
Expected: OK.

- [ ] **Step 5: Commit**

```bash
git add herdr_review/runner.py tests/unit/test_runner_start.py tests/unit/test_runner_wait.py
git commit -m "feat: the runner reads agy's state: a dialog blocks it, its tasks keep it working"
```

---

### Task 6: Nothing is typed into an agy dialog

**Files:**
- Modify: `herdr_review/runner.py` (`_send_review_prompt`, `_prompt_current`, `collect`, `autodecide`),
  `skills/auto-decide/SKILL.md`
- Test: `tests/unit/test_runner_collect.py`

**Interfaces:**
- Consumes: `Runner._agy_confirms`, `AGY_CONFIRM_REASON`, `write_agy_state` (Task 5).
- Produces: `Runner._held_by_dialog(name) -> bool`; `autodecide()` adds `"orchestrator_confirm": True` for an agy
  orchestrator whose state says `confirm`.

- [ ] **Step 1: Write the failing tests** (in `tests/unit/test_runner_collect.py`; import `PACKAGE_ROOT`, `write_agy_state`)

```python
class AgyPromptTest(RunnerBase):
    """agy's file dialog is invisible to herdr, which would accept a prompt and type it into the dialog."""

    def setUp(self):
        super().setUp()
        self.run_dir = make_run(self.root, self.repo, reviewers=("agy",), fixer="agy")
        self.r = self.runner(self.run_dir)
        self.r.start_reviewers()
        self.n = "hrtest-agy"

    def prompts(self, name: str = "hrtest-agy") -> int:
        return len([c for c in self.herdr.calls_named("agent_prompt") if c[1] == name])

    def test_run_prompt_types_nothing_into_a_dialog(self):
        write_agy_state(self.run_dir, self.n, confirm=True)
        before = self.prompts()
        out = self.r.prompt(self.n, retry=True)
        self.assertEqual((out["state"], out["reason"]), ("blocked", "agy waits for a confirmation"))
        self.assertEqual(self.prompts(), before)
        self.assertEqual(int(self.r.status.agent(self.n).get("retries", 0)), 0)

    def test_the_fixers_task_waits_while_a_dialog_is_up(self):
        self.r.start_fixer()
        task = self.run_dir / "fix-auto.md"
        task.write_text("fix\n")
        write_agy_state(self.run_dir, "hrtest-fixer", confirm=True)
        self.assertEqual(self.r.prompt("hrtest-fixer", file=str(task))["state"], "blocked")
        self.assertEqual(self.prompts("hrtest-fixer"), 0)

    def test_a_dialog_that_appears_after_collects_look_gets_no_reprompt(self):
        self.r.status.set_agent_state(self.n, "done")
        self.herdr.agent_status[self.n] = ["done"]
        write_agy_state(self.run_dir, self.n)                 # idle at collect's look
        look, before = self.r._observe, self.prompts()

        def observe(name):
            result = look(name)
            write_agy_state(self.run_dir, name, confirm=True)  # the dialog comes up right after
            return result

        with mock.patch.object(self.r, "_observe", observe):
            out = self.r.collect()
        self.assertIn(self.n, out["pending"])
        self.assertEqual(self.prompts(), before)
        a = self.r.status.agent(self.n)
        self.assertEqual((a["state"], int(a.get("collect_retries", 0))), ("blocked", 0))

    def test_collect_neither_reprompts_nor_fails_a_busy_agy_reviewer(self):
        self.r.status.set_agent_state(self.n, "idle")
        self.r.status.agent(self.n)["collect_retries"] = 1     # a second miss would fail it
        self.r.status.mark_agent(self.n)
        self.r.status.save()
        self.herdr.agent_status[self.n] = ["done"]
        write_agy_state(self.run_dir, self.n, tasks=1)
        out = self.r.collect()
        self.assertIn(self.n, out["pending"])
        self.assertEqual(out["failed"], {})
        self.assertEqual(self.r.status.agent(self.n)["state"], "working")

    def test_a_review_written_while_agys_tasks_run_is_not_collected_yet(self):
        (self.run_dir / "reviews" / "agy.md").write_text(GOOD_REVIEW)
        self.r.status.set_agent_state(self.n, "done")
        self.herdr.agent_status[self.n] = ["done"]
        write_agy_state(self.run_dir, self.n, tasks=1)
        out = self.r.collect()
        self.assertEqual((self.n in out["pending"], self.n in out["collected"]), (True, False))

    def agy_orchestrator(self):
        self.r.status.set("orchestrator", {"name": "hrtest-orch", "profile": "agy", "kind": "agy",
                                           "tab": "w1:t1", "pane": "w1:p1"})
        self.r.status.save()

    def test_autodecide_reports_an_agy_orchestrator_waiting_for_a_confirmation(self):
        self.agy_orchestrator()
        write_agy_state(self.run_dir, "hrtest-orch", confirm=True)
        out = self.r.autodecide()
        self.assertEqual((out["autodecide"], out.get("orchestrator_confirm")), (True, True))
        write_agy_state(self.run_dir, "hrtest-orch")
        self.assertNotIn("orchestrator_confirm", self.r.autodecide())

    def test_autodecide_says_nothing_of_a_claude_orchestrator(self):
        write_agy_state(self.run_dir, "hrtest-orch", confirm=True)
        self.assertNotIn("orchestrator_confirm", self.r.autodecide())

    def test_the_auto_decide_skill_does_not_type_into_an_agy_dialog(self):
        text = (PACKAGE_ROOT / "skills" / "auto-decide" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn('`"orchestrator_confirm": true`', text)
```

(Add `from unittest import mock` if missing.)

- [ ] **Step 2: Run them to see them fail**

Run: `python3 -m unittest tests.unit.test_runner_collect -v`
Expected: the new tests fail (prompts sent; no `orchestrator_confirm`).

- [ ] **Step 3: Implement**

- `_held_by_dialog(name)`: False unless `_agy_confirms(name)`; otherwise log `f"{name}: {AGY_CONFIRM_REASON}; nothing
  sent"`, set `blocked` with the reason unless the agent is terminal or already `blocked`/`blocked-start`, return True.
- Call it before every send: in `_send_review_prompt` (return); in `_prompt_current` after the refused and busy
  checks, before the text and the `retries` increment (return `{"name": name, **self._summary(name)}`); in
  `collect`'s re-prompt inside the transaction, before `collect_retries = 1` (append to `pending`, continue).
- `autodecide()`: when `status.data["orchestrator"]["kind"] == "agy"` and its state says `confirm`, add
  `"orchestrator_confirm": True`.
- `skills/auto-decide/SKILL.md`, step 4, before the command: "When step 3's JSON carries `"orchestrator_confirm": true`,
  do not run this command: the orchestrator (agy) waits on a confirmation dialog in its tab, and a typed message could
  approve it. Tell the user «режим переключён; оркестратор ждёт подтверждения в своей вкладке — ответьте там, новый
  режим он увидит на следующем вызове runner», and go to step 5."

- [ ] **Step 4: Run the runner tests**

Run: `python3 -m unittest tests.unit.test_runner_collect tests.unit.test_runner_start tests.unit.test_runner_wait tests.unit.test_runner_codex_update -v`
Expected: OK.

- [ ] **Step 5: Commit**

```bash
git add herdr_review/runner.py skills/auto-decide/SKILL.md tests/unit/test_runner_collect.py
git commit -m "feat: nothing is typed into an agy dialog"
```

---

### Task 7: Prompts for agy agents

**Files:**
- Create: `prompts/agy.md`, `prompts/agy-orchestrator.md`
- Modify: `herdr_review/scope.py`, `herdr_review/launch.py`, `prompts/reviewer.md`, `prompts/fixer-auto.md`,
  `prompts/fixer-decision.md`, `prompts/orchestrator.md`
- Test: `tests/unit/test_prompts.py`, `tests/unit/test_launch.py`

**Interfaces:**
- Produces: `scope.kind_rules(kind: str, role: str, runner: Path | str) -> str` — `role` is `"worker"` (reviewer,
  fixer) or `"orchestrator"`; `""` for kinds other than agy, else `"\n\n"` + the block, stripped;
  `fixer_skeleton(kind, scope, run_dir, runner=RUNNER_PATH, agent_kind: str = "")`.

- [ ] **Step 1: Write the failing tests**

In `tests/unit/test_prompts.py`: import `kind_rules`; add `"KIND_RULES"` to the `EXPECTED` sets of `reviewer.md`,
`fixer-auto.md`, `fixer-decision.md`, `orchestrator.md`; add `"agy.md": {"RUNNER"}` and
`"agy-orchestrator.md": {"RUNNER"}`; add:

```python
class AgyRulesTest(unittest.TestCase):
    def test_other_kinds_get_no_block(self):
        for kind in ("claude", "codex", "grok", "gemini", "opencode"):
            self.assertEqual(kind_rules(kind, "worker", "/r/herdr-review"), "")
            self.assertEqual(kind_rules(kind, "orchestrator", "/r/herdr-review"), "")

    def test_the_workers_block(self):
        text = kind_rules("agy", "worker", "/opt/hr/bin/herdr-review")
        self.assertTrue(text.startswith("\n\n## Antigravity CLI\n"))
        for phrase in ('set `BypassSandbox` to true for `"/opt/hr/bin/herdr-review" exclusive …`, `git add`, `git commit`',
                       "Set no timer to poll it.", "reply DONE only after every command you started has ended",
                       "read the repository's `CLAUDE.md` files", "`.claude/rules/`"):
            self.assertIn(phrase, text)

    def test_the_orchestrators_block(self):
        text = kind_rules("agy", "orchestrator", "/opt/hr/bin/herdr-review")
        for phrase in ('Run every `"/opt/hr/bin/herdr-review" …` and `herdr …` command with `BypassSandbox` set to true.',
                       "`run wait` moves to the background: end your turn", "start no second `run wait`"):
            self.assertIn(phrase, text)

    def test_only_an_agy_fixers_skeleton_carries_the_block(self):
        args = ("auto", "commits", "/run", "/opt/hr/bin/herdr-review")
        self.assertIn("## Antigravity CLI", fixer_skeleton(*args, agent_kind="agy"))
        self.assertEqual(fixer_skeleton(*args), fixer_skeleton(*args, agent_kind="codex"))
        self.assertNotIn("Antigravity", fixer_skeleton(*args))

    def test_the_orchestrator_knows_agys_dialogs(self):
        values = {k: "v" for k in EXPECTED["orchestrator.md"]}
        values.update(KIND_RULES="", RUNNER="/opt/hr/bin/herdr-review", RUN_DIR="/run")
        text = render_file(PROMPTS_DIR / "orchestrator.md", values)
        for phrase in (
            "Antigravity's (agy) dialogs are known by their question and by the key hint that starts `↑/↓ Navigate`",
            "`Allow creation of this file?`", 'Never choose an "always allow" option',
            '`"/opt/hr/bin/herdr-review" run fail <name> --reason "agy trust dialog" --run "/run"`',
            "or agy's own background task",
            "| Choosing an \"always allow\" option in agy's dialog | `enter` on the first option, or move to `No` first. |",
        ):
            self.assertIn(phrase, text)
```

In `tests/unit/test_launch.py`:

```python
    def test_only_agy_agents_get_agys_rules(self):
        self.use_agy(fixer="agy-rv")
        run_dir = Path(self.launch_agy()["run_dir"])
        self.assertIn("## Antigravity CLI", (run_dir / "prompts" / "agy-rv.md").read_text())
        self.assertNotIn("Antigravity CLI", (run_dir / "prompts" / "codex.md").read_text())
        orch = (run_dir / "orchestrator.md").read_text()
        self.assertIn("keeps `.git` read-only", orch)               # in the fixer's task skeletons
        self.assertNotIn("start no second `run wait`", orch)        # a claude orchestrator
        self.use_agy(reviewers=("codex",), orchestrator="agy-orch", fixer="codex")
        orch = (Path(self.launch_agy(run_id="hragyo")["run_dir"]) / "orchestrator.md").read_text()
        self.assertIn("start no second `run wait`", orch)
        self.assertNotIn("keeps `.git` read-only", orch)
```

- [ ] **Step 2: Run them to see them fail**

Run: `python3 -m unittest tests.unit.test_prompts tests.unit.test_launch -v`
Expected: `cannot import name 'kind_rules'`.

- [ ] **Step 3: Write the blocks**

`prompts/agy.md`:

```
## Antigravity CLI

These rules are for your harness and override the heavy-command rules where they differ.

- Your shell tool runs commands in a sandbox that cannot reach herdr or the runner, keeps `.git` read-only and has no network. From the first call, set `BypassSandbox` to true for `"{RUNNER}" exclusive …`, `git add`, `git commit`, and any command that needs the network or files outside the repository and the run directory.
- A command may move to the background. You may then end your turn: you are woken when it ends. Set no timer to poll it. Write your result and reply DONE only after every command you started has ended and you have read its output.
- You do not load `CLAUDE.md` on your own: read the repository's `CLAUDE.md` files (the root's and those of the directories you work in) and `.claude/rules/`, if present, and follow them.
```

`prompts/agy-orchestrator.md`:

```
## Antigravity CLI

These rules are for your harness.

- Your shell tool runs commands in a sandbox that cannot reach herdr or the runner. Run every `"{RUNNER}" …` and `herdr …` command with `BypassSandbox` set to true.
- `run wait` moves to the background: end your turn; you are woken when it ends. Set no timer to poll it, and start no second `run wait` while one runs.
- You do not load `CLAUDE.md` on your own: read the repository's `CLAUDE.md` files (the root's and those of the directories of the files you check) and `.claude/rules/`, if present, and follow them.
```

- [ ] **Step 4: Wire them**

- `kind_rules` in `scope.py`, next to `exclusive_rules`; `fixer_skeleton` fills `{KIND_RULES}` with
  `kind_rules(agent_kind, "worker", runner)`.
- Put `{KIND_RULES}` at the end of a line, so an empty value changes nothing: after "…say so in the review." in
  `reviewer.md`'s Heavy Commands paragraph; after the "While you wait for your turn…" paragraph in both fixer
  templates; at the end of ground rule 8 in `orchestrator.md`.
- `launch.py`: reviewers get `kind_rules(rv["kind"], "worker", runner_path)`, the orchestrator
  `kind_rules(orch["kind"], "orchestrator", runner_path)`, and both `fixer_skeleton` calls `agent_kind=fixer["kind"]`.
- `orchestrator.md`:
  - Phase 2 step 1: "— its command in the build queue, or a grok background task —" becomes "— its command in the
    build queue, a grok background task, or agy's own background task —".
  - Under `blocked`, after the OpenCode bullet:

    ```
         * Antigravity's (agy) dialogs are known by their question and by the key hint that starts `↑/↓ Navigate`. A command (`Requesting permission for:` over `Run this command?`) or a file (`Allow creation of this file?`) is decided by the rules above: confirm with `enter` while the cursor `>` is on the first option; refuse by moving with `down` to the `No` option, reading the screen to see the cursor there, then `enter`. Never choose an "always allow" option: one of them is saved into the user's `settings.json`. A refusal ends that agent's turn, so the prompt that follows a refusal reaches it. A question (`esc Skip`): `esc`, then answer with `herdr agent prompt`. agy asking to trust the folder: `"{RUNNER}" run fail <name> --reason "agy trust dialog" --run "{RUN_DIR}"`;
    ```
  - Red flags table: ``| Choosing an "always allow" option in agy's dialog | `enter` on the first option, or move to `No` first. |``

- [ ] **Step 5: Run the tests**

Run: `python3 -m unittest tests.unit.test_prompts tests.unit.test_launch tests.unit.test_cli -v`
Expected: OK (fix any pinned phrase only where this task changed its sentence).

- [ ] **Step 6: Commit**

```bash
git add prompts/ herdr_review/scope.py herdr_review/launch.py tests/unit/test_prompts.py tests/unit/test_launch.py
git commit -m "feat: agy agents leave the sandbox for herdr, the runner and git, and the orchestrator answers agy"
```

---

### Task 8: End to end through the fake herdr

**Files:**
- Test: `tests/bats/run.bats`

**Interfaces:**
- Consumes: everything above.

- [ ] **Step 1: Add the test**

```bash
@test "run: an agy reviewer starts with session settings, and its dialog blocks it" {
  printf '#!/bin/sh\nexit 0\n' > "$TMP/bin/agy"; chmod +x "$TMP/bin/agy"
  mkdir -p "$HOME/.gemini/antigravity-cli"
  echo '{"statusLine": {"type": "command", "command": "echo mine"}}' > "$HOME/.gemini/antigravity-cli/settings.json"
  cat > "$XDG_CONFIG_HOME/herdr-review/config.yaml" <<EOF
profiles:
  claude-opus: {kind: claude, args: [--model, opus]}
  agy-rv: {kind: agy, args: [--mode, auto]}
presets:
  default: {reviewers: [agy-rv], orchestrator: claude-opus, fixer: claude-opus}
settings: {runs_dir: $TMP/runs, checkin_sec: 1}
EOF
  chmod 600 "$XDG_CONFIG_HOME/herdr-review/config.yaml"
  run "$HR" launch --json
  [ "$status" -eq 0 ]
  RUN="$(run_dir_of)"; export HERDR_REVIEW_RUN="$RUN"
  N="$(agent_name "$RUN" 0)"
  settings="$RUN/agy/$N.settings.json"
  json_has "$(cat "$settings")" "'$(cd "$REPO" && pwd -P)' in d['trustedWorkspaces'] and d['statusLine']['command'].endswith(\"--chain 'echo mine'\")"
  run "$HR" run start-reviewers
  [ "$status" -eq 0 ]
  grep -q "agent start $N --kind agy --pane w1:p3 --timeout 300000 -- --settings $settings --add-dir $RUN --mode auto\$" "$FAKE_HERDR_LOG"
  cmd="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["statusLine"]["command"])' "$settings")"
  out="$(echo '{"agent_state": "tool_use", "tool_confirmation_pending": true}' | sh -c "$cmd")"
  [ "$out" = "mine" ]
  echo "{\"agent_get\": {\"$N\": [\"done\"]}}" > "$FAKE_HERDR_SCENARIO"
  run "$HR" run wait
  [ "$status" -eq 0 ]
  json_has "$output" "d['agents']['$N']['state']=='blocked' and d['agents']['$N']['reason']=='agy waits for a confirmation'"
}
```

- [ ] **Step 2: Run it**

Run: `bats tests/bats/run.bats -f agy`
Expected: PASS (the behaviour exists since Tasks 1–6; a failure means a gap there — fix it with a unit test first).
Without bats installed, say so and run `tests/run.sh unit`.

- [ ] **Step 3: Commit**

```bash
git add tests/bats/run.bats
git commit -m "test: an agy reviewer through the fake herdr"
```

---

### Task 9: Example config and documentation

**Files:**
- Modify: `config.example.yaml`, `README.md`, `tests/SMOKE.md`, `CHANGELOG.md`
- Test: `tests/unit/test_config.py`

- [ ] **Step 1: Write the failing test** (in `test_the_example_config_is_valid`)

```python
        self.assertEqual((cfg.profiles["agy"].kind, cfg.profiles["agy"].args),
                         ("agy", ["--model", "gemini-4-neon-high", "--mode", "auto"]))
        self.assertNotIn("agy", cfg.presets["default"].reviewers)
```

Run: `python3 -m unittest tests.unit.test_config -v` — Expected: FAIL (`KeyError: 'agy'`).

- [ ] **Step 2: Add the profile to `config.example.yaml`**

In the header comments, after the OpenCode paragraph:

```yaml
#
# Every profile of kind agy (Antigravity CLI) starts with session-only settings (--settings): they trust the
# repository for that session and make herdr-review's sensor agy's status line, which keeps agy's state for the
# runner and shows your own status line. Nothing under ~/.gemini is written. herdr-review adds --add-dir with the run
# directory itself, so an agy profile needs none; it expands `~` in --add-dir, which agy does not. Auto mode runs
# commands in a sandbox that cannot reach herdr and keeps .git read-only; the prompts send those commands outside it.
```

In `profiles`, after `grok`:

```yaml
  agy:
    kind: agy                    # Antigravity CLI; `agy models` lists the model ids
    args: [--model, gemini-4-neon-high, --mode, auto]
    # args: [--model, gemini-4-neon-high, --dangerously-skip-permissions]
```

Run: `python3 -m unittest tests.unit.test_config -v` — Expected: OK.

- [ ] **Step 3: Document**

- `README.md`: Requirements — agy among the CLIs, "checked with agy 1.5.20 and herdr 0.9.5; agy's auto mode needs a
  personal account (use yolo otherwise)". Mode table row: ``| `agy` | `--mode auto` | `--dangerously-skip-permissions` |``.
  An **Antigravity CLI** paragraph next to the OpenCode one: session settings and sensor (state fields only, the user's
  settings untouched, their status line shown), the run directory added and `~` expanded, the profile's `--settings`
  merged, auto mode's sandbox and `BypassSandbox`, `CLAUDE.md` read through the prompt, a confirmation shows ` ❓`
  even when herdr says `done`, background tasks keep ` ⏳` for at most 30 minutes, the trust dialog never answered.
  Troubleshooting: an agy agent ✗ with the trust refusal; an agy tab ❓ while herdr shows done.
- `tests/SMOKE.md`, item 14: a run with an agy profile (`gemini-3.8-flash-low`) as reviewer, orchestrator and fixer
  finishes with no dialog for a human; `~/.gemini/antigravity-cli/settings.json` is unchanged afterwards.
- `CHANGELOG.md`, under `## [Unreleased]` → `### Added`: agents of kind `agy` (session settings and sensor,
  confirmations and background tasks, trust dialog refused, prompts, `auto-decide` and `launch` never type into an agy
  dialog).

- [ ] **Step 4: Run everything and commit**

Run: `tests/run.sh` — Expected: unit and bats OK.

```bash
git add config.example.yaml README.md tests/SMOKE.md CHANGELOG.md tests/unit/test_config.py
git commit -m "docs: agy agents in the README, the example config and the changelog"
```

---

### Task 10: Verify on a live agy

**Files:**
- Modify only what the run shows to be wrong, each fix with a test first.

- [ ] **Step 1: Ask the owner**

This run uses the owner's Gemini quota. Say what it does and wait for a yes. Without one, stop here and report.

- [ ] **Step 2: Run it**

A throwaway repository outside any project (one commit on a branch with a small bug to find), a temporary config
(`HERDR_REVIEW_CONFIG`) with one profile `agy-flash: {kind: agy, args: [--model, gemini-3.8-flash-low, --mode, auto]}`
as reviewer, orchestrator and fixer, `autodecide: true`, `runs_dir` in a temporary directory under
`~/.local/state/`. From that repository: `<worktree>/bin/herdr-review launch --preset default --description "agy smoke"`.

- [ ] **Step 3: Check, and record each answer for the owner**

- no trust dialog; `~/.gemini/antigravity-cli/settings.json` unchanged (compare checksums);
- `launch`'s `agent prompt --until working` succeeds and `herdr-review status` shows the agy agents `working`;
- auto mode approves the orchestrator's `herdr agent …` and runner commands sent with `BypassSandbox`;
- whether the reviewer's `git clone` into scratch works inside the sandbox;
- `run wait` in the background wakes the orchestrator;
- the run reaches `report.md` with no dialog left for a human; how any dialog looks in a run's tab;
- `esc` interrupts a working agy agent (try once on the reviewer);
- ask a spare agy agent to use its question tool: how the dialog looks and whether the state says `confirm`.

- [ ] **Step 4: Fix what failed**

If auto mode prompts the orchestrator's own commands: add to the orchestrator's session settings
`permissions.allow` rules for exactly `command(herdr agent)`, the runner's `run` and its `status` — never `exclusive` —
with a unit test in `test_agy.py`; run the smoke again. If that still prompts, make the README recommend yolo for an
agy orchestrator and tell the owner. Any other failure: report it with the evidence before changing behaviour the
design decided.

- [ ] **Step 5: Clean up**

`herdr-review close <run dir>`, remove the temporary repository, config and runs directory.
