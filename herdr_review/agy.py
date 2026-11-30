"""What a run does for its agy (Antigravity CLI) agents: session settings that trust the repository and install the
sensor (sensor.py) as agy's status line, the arguments the agents start with, and the state the sensor keeps.

agy takes `--settings`, a JSON object of settings.json keys, for one session and never saves it; nothing under
~/.gemini is written here."""
from __future__ import annotations

import json
import os
import shlex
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


def load_settings(value: str | None, repo: Path, home: Path) -> dict:
    """A profile's --settings as a dict: {} for none; inline JSON when it starts with `{`, else a file, relative to the
    repository the agent starts in. The messages never hold the content, which may carry a key."""
    if value is None:
        return {}
    if value.lstrip().startswith("{"):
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
    line = settings.get("statusLine") if isinstance(settings, dict) else None
    if not isinstance(line, dict) or line.get("type") != "command":
        return None
    command = line.get("command")
    return command if isinstance(command, str) and command else None


def user_status_line(home: Path) -> str | None:
    """The command of the user's own status line in agy's settings; None without one."""
    try:
        data = json.loads((Path(home) / USER_SETTINGS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _status_line_command(data)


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
    return {**base, "trustedWorkspaces": trusted, "statusLine": {"type": "command", "command": command}}


def prepare(run_dir: Path, repo: Path, runner: Path | str, agent: str, args: list[str], home: Path) -> list[str]:
    """Write the session settings of <agent>, whose profile passes <args>, and return the arguments it starts with: the
    settings, the run directory, where it writes, and the profile's own args. The sensor shows the status line of the
    profile's settings, else the user's."""
    value, rest = split_settings(args)
    base = load_settings(value, repo, home)
    chain = _status_line_command(base) or user_status_line(home)
    agy_dir(run_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
    path = settings_path(run_dir, agent)
    document = session_settings(repo, base, sensor_command(runner, state_path(run_dir, agent), chain))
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


def busy_line(state: dict) -> str | None:
    """What agy still waits for or works at, as `background` names it; None when it is idle with nothing pending."""
    parts = [f"{n} {what}{'' if n == 1 else 's'}" for n, what in (
        (state.get("tasks"), "background task"), (state.get("subagents"), "subagent"),
        (state.get("pending_input"), "queued prompt")) if isinstance(n, int) and n > 0]
    if parts:
        return "agy: " + ", ".join(parts)
    agent_state = state.get("agent_state")
    if isinstance(agent_state, str) and agent_state not in ("", "idle"):
        return f"agy: {agent_state}"
    return None
