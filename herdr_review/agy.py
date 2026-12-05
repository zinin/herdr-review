"""What a run does for its agy (Antigravity CLI) agents: session settings that trust the repository and install the
sensor (sensor.py) as agy's status line, the arguments the agents start with, and the state the sensor keeps.

agy takes `--settings`, a JSON object of settings.json keys, for one session and never saves it; nothing under
~/.gemini is written here."""
from __future__ import annotations

import json
import os
import shlex
from collections.abc import Sequence
from pathlib import Path

AGY_DIR = "agy"
USER_SETTINGS = Path(".gemini") / "antigravity-cli" / "settings.json"      # under the home directory


class AgyError(ValueError):
    """A profile's --settings that cannot be used."""


def agy_dir(run_dir: Path | str) -> Path:
    return Path(run_dir) / AGY_DIR


def settings_path(run_dir: Path | str, agent: str) -> Path:
    return agy_dir(run_dir) / f"{agent}.settings.json"


def state_path(run_dir: Path | str, agent: str) -> Path:
    return agy_dir(run_dir) / f"{agent}.state.json"


def _expand(value: str, home: Path) -> str:
    """<value> with a leading `~` expanded, which neither herdr nor agy does."""
    if value == "~" or value.startswith("~/"):
        return str(home) + value[1:]
    return os.path.expanduser(value)       # ~user, or no ~ at all


def split_settings(args: list[str]) -> tuple[str | None, list[str]]:
    """(the value of the last --settings, the args without any), both `--settings v` and `--settings=v`."""
    value, rest = None, []
    it = iter(args)
    for a in it:
        if a == "--settings":
            value = next(it, None)
            if value is None:
                raise AgyError("--settings needs a value")
        elif a.startswith("--settings="):
            value = a[len("--settings="):]
        else:
            rest.append(a)
    return value, rest


def _parses_as_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def load_settings(value: str | None, repo: Path, home: Path) -> dict:
    """A profile's --settings as a dict: {} for none; inline JSON when it starts with `{` or parses as JSON at all, else
    a file, relative to the repository the agent starts in. The messages never hold the content, which may carry a
    key."""
    if value is None:
        return {}
    if value.lstrip().startswith("{") or _parses_as_json(value):
        where, text = "--settings", value
    else:
        path = Path(_expand(value, home))
        if not path.is_absolute():
            path = Path(repo) / path
        where = f"--settings file {path}"
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise AgyError(f"{where}: cannot read: {getattr(e, 'strerror', None) or type(e).__name__}") from e
    try:
        data = json.loads(text)
    except ValueError as e:
        raise AgyError(f"{where}: not a JSON object") from e
    if not isinstance(data, dict):
        raise AgyError(f"{where}: not a JSON object")
    return data


def expand_paths(args: list[str], home: Path) -> list[str]:
    """<args> with `~` expanded in the values of --add-dir, both forms."""
    out: list[str] = []
    is_value = False
    for a in args:
        if is_value:
            out.append(_expand(a, home))
        elif a.startswith("--add-dir="):
            out.append("--add-dir=" + _expand(a[len("--add-dir="):], home))
        else:
            out.append(a)
        is_value = not is_value and a == "--add-dir"
    return out


def _status_line_command(settings: object) -> str | None:
    """The command of the status line in <settings>, read as agy reads it: `type` defaults to "command"; None for a line
    with `"enabled": false`, whose command agy does not run."""
    line = settings.get("statusLine") if isinstance(settings, dict) else None
    if not isinstance(line, dict) or line.get("type", "command") != "command" or line.get("enabled") is False:
        return None
    command = line.get("command")
    return command if isinstance(command, str) and command else None


def _user_settings(home: Path) -> dict:
    """The user's agy settings, read only; {} without a usable file."""
    try:
        data = json.loads((Path(home) / USER_SETTINGS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def user_status_line(home: Path) -> str | None:
    """The command of the user's own status line in agy's settings; None without one."""
    return _status_line_command(_user_settings(home))


def _safe_prefix_word(runner: Path | str) -> str | None:
    """<runner> as a single unquoted word for agy's command(...) prefix rules; None when quoting would be needed
    (agy disables prefix matching on quoted executables and splits unquoted spaces into separate words)."""
    word = str(runner)
    return word if word and not word.lower().startswith("regex:") and shlex.quote(word) == word else None


def orchestrator_rules(runner: Path | str) -> list[str]:
    """Allow rules for an agy orchestrator's own commands, which auto mode otherwise judges and may ask about with
    nobody there to answer: herdr's agent commands the orchestrator's prompt uses — read, send-keys and prompt — and
    the runner's unquoted run and status when the runner path needs no quoting. Never `exclusive`, which runs any
    command."""
    rules = ["command(herdr agent read)", "command(herdr agent send-keys)", "command(herdr agent prompt)"]
    word = _safe_prefix_word(runner)
    if word is not None:
        rules.extend(f"command({word} {sub})" for sub in ("run", "status"))
    return rules


def delegate_rules(runner: Path | str) -> list[str]:
    """Allow rules for an agy delegate's unquoted runner commands — finish, fail, notify and phase — when the runner
    path needs no quoting. Never `exclusive`, which runs any command."""
    word = _safe_prefix_word(runner)
    if word is None:
        return []
    return [f"command({word} run {sub})" for sub in ("finish", "fail", "notify", "phase")]


def _permissions(user: object, own: object, allow: list[str]) -> dict:
    """The permissions of a session that adds <allow>: the rules of the user's settings (<user>) and of the profile's
    (<own>) stay, whether agy merges a session's permissions with the user's or puts them in their place."""
    merged = dict(own) if isinstance(own, dict) else {}
    for key in ("allow", "ask", "deny"):
        rules: list = []
        for source in (user, own, {"allow": allow}):
            values = source.get(key) if isinstance(source, dict) else None
            for rule in values if isinstance(values, list) else []:
                if rule not in rules:
                    rules.append(rule)
        if rules:
            merged[key] = rules
    return merged


def sensor_command(runner: Path | str, state: Path, chain: str | None) -> str:
    """The shell command agy runs as its status line."""
    words = [str(runner), "sensor", str(state)]
    if chain:
        words += ["--chain", chain]
    return shlex.join(words)


def session_settings(repo: Path, base: dict, command: str) -> dict:
    """<base>, a profile's own settings, with the repository trusted and <command> as the status line."""
    trusted = base.get("trustedWorkspaces")
    trusted = list(trusted) if isinstance(trusted, list) else []
    for path in (str(repo), os.path.realpath(repo)):
        if path not in trusted:
            trusted.append(path)
    return {**base, "trustedWorkspaces": trusted,
            "statusLine": {"type": "command", "command": command, "enabled": True}}


def prepare(run_dir: Path, repo: Path, runner: Path | str, agent: str, args: list[str], home: Path,
            orchestrator: bool = False, extra_allow: Sequence[str] = ()) -> list[str]:
    """Write the session settings of <agent>, whose profile passes <args>, and return the arguments it starts with: the
    settings, the run directory, where it writes, and the profile's own args. The sensor shows the status line of the
    profile's settings, else the user's. The <orchestrator>'s settings also allow its own commands, and <extra_allow>
    adds further allow rules (merging user and profile permissions whenever any allow rules are added)."""
    value, rest = split_settings(args)
    base = load_settings(value, repo, home)
    chain = _status_line_command(base) or user_status_line(home)
    agy_dir(run_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
    path = settings_path(run_dir, agent)
    document = session_settings(repo, base, sensor_command(runner, state_path(run_dir, agent), chain))
    allow = (orchestrator_rules(runner) if orchestrator else []) + list(extra_allow)
    if allow:
        document["permissions"] = _permissions(_user_settings(home).get("permissions"), base.get("permissions"), allow)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(document, indent=2, ensure_ascii=False) + "\n")
    return ["--settings", str(path), "--add-dir", str(run_dir), *expand_paths(rest, home)]


def read_state(run_dir: Path, agent: str) -> dict | None:
    """What the sensor last wrote for <agent>; None when there is no usable file."""
    try:
        data = json.loads(state_path(run_dir, agent).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def confirms(state: dict | None) -> bool:
    """Whether the sensor's <state> says agy waits for a confirmation: only a `confirm` that is `True` does."""
    return isinstance(state, dict) and state.get("confirm") is True


def busy_line(state: dict) -> str | None:
    """What agy still waits for or works at, as `background` names it; None when it is idle with nothing pending. Its
    `error` state (a quota or API failure) counts as no work, like `idle`; any other state, an unknown one too, is
    work."""
    parts = [f"{n} {what}{'' if n == 1 else 's'}" for n, what in (
        (state.get("tasks"), "background task"), (state.get("subagents"), "subagent"),
        (state.get("pending_input"), "queued prompt")) if isinstance(n, int) and n > 0]
    if parts:
        return "agy: " + ", ".join(parts)
    agent_state = state.get("agent_state")
    if isinstance(agent_state, str) and agent_state not in ("", "idle", "error"):
        return f"agy: {agent_state}"
    return None
