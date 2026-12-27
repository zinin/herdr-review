"""What a run does for its agy (Antigravity CLI) agents: session settings that trust the repository and install the
sensor (sensor.py) as agy's status line, the arguments the agents start with, and the state the sensor keeps.

agy takes `--settings`, a JSON object of settings.json keys, for one session and never saves it; nothing under
~/.gemini is written here."""
from __future__ import annotations

import json
import os
import shlex
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

AGY_DIR = "agy"
USER_SETTINGS = Path(".gemini") / "antigravity-cli" / "settings.json"      # under the home directory

READY_TIMEOUT_SEC = 30.0
READY_SUBSEQUENT_TIMEOUT_SEC = 10.0
READY_SETTLE_SEC = 10.0
READY_POLL_SEC = 0.25
READY_LIVENESS_SEC = 2.0
PROMPT_CONFIRM_SEC = 15.0
PROMPT_STALL_GRACE_SEC = 10.0
PROMPT_POLL_SEC = 0.25
STARTUP_STATES = frozenset({"authenticating", "initializing"})

AGY_CONFIRM_REASON = "agy waits for a confirmation"
AGY_ERROR_REASON = "agy entered error state after prompt"
AGY_STALLED_IDLE_REASON = "herdr reported working, but agy sensor stayed idle"
AGY_EXITED_REASON = "agent exited before its interface was ready"


@dataclass(frozen=True)
class ReadyResult:
    status: Literal["ready", "timeout", "exited"]
    state: dict | None = None


@dataclass(frozen=True)
class PromptCheck:
    outcome: Literal["working", "confirm", "error", "stalled", "fallback"]
    state: dict | None = None
    min_work_seq: int | None = None


@dataclass(frozen=True)
class PreRetryCheck:
    outcome: Literal["idle", "working", "confirm", "error", "missing"]
    state: dict | None
    prior_error: bool
    prior_active: bool
    min_work_seq: int | None = None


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


def is_settled_ready(state: dict) -> bool:
    """Whether <state> indicates agy finished initial startup and is ready for dialog inspection / prompting."""
    if confirms(state):
        return True
    agent_state = state.get("agent_state")
    if isinstance(agent_state, str) and agent_state in STARTUP_STATES:
        return False
    cw = state.get("context_window")
    if isinstance(cw, int) and not isinstance(cw, bool) and cw == 0:
        return False
    return True


_is_settled_ready = is_settled_ready


def _seq(state: dict | None) -> int | None:
    if not isinstance(state, dict):
        return None
    val = state.get("seq")
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def _last_work_seq(state: dict | None) -> int | None:
    if not isinstance(state, dict):
        return None
    val = state.get("last_work_seq")
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def _has_new_work_seq(
    state: dict | None,
    before_state: dict | None,
    *,
    min_work_seq: int | None = None,
) -> bool:
    cur_work = _last_work_seq(state)
    if cur_work is None:
        return False
    bounds: list[int] = []
    if min_work_seq is not None:
        bounds.append(min_work_seq)
    if isinstance(before_state, dict):
        prev_seq = _seq(before_state)
        prev_work = _last_work_seq(before_state)
        if prev_seq is not None:
            bounds.append(prev_seq)
        if prev_work is not None:
            bounds.append(prev_work)
    if not bounds:
        return False
    return cur_work > max(bounds)


def _advance_prior_flags(
    state: dict | None,
    *,
    before_state: dict | None,
    prior_error: bool,
    prior_active: bool,
    min_work_seq: int | None,
) -> tuple[bool, bool, int | None]:
    if isinstance(state, dict) and not is_same_snapshot(state, before_state):
        if prior_error and (
            state.get("agent_state") != "error"
            or _has_new_work_seq(state, before_state, min_work_seq=min_work_seq)
        ):
            prior_error = False
        if prior_active and not is_active_work_state(state):
            prior_active = False
            seq_vals = [v for v in (min_work_seq, _seq(state), _last_work_seq(state)) if v is not None]
            min_work_seq = max(seq_vals) if seq_vals else 0
    return prior_error, prior_active, min_work_seq


def _count_field(state: dict | None, key: str) -> int:
    if not isinstance(state, dict):
        return 0
    val = state.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) and val > 0 else 0


def wait_for_state(
    run_dir: Path,
    agent: str,
    *,
    check_alive: Callable[[], bool] | None = None,
    timeout_sec: float = READY_TIMEOUT_SEC,
    settle_sec: float = READY_SETTLE_SEC,
    poll_sec: float = READY_POLL_SEC,
    liveness_sec: float = READY_LIVENESS_SEC,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> ReadyResult:
    """Wait until agy's sensor writes a settled state file, the agent exits, or the readiness deadline expires."""
    poll_sec = poll_sec if poll_sec > 0 else READY_POLL_SEC
    start = clock()
    deadline = start + max(0.0, timeout_sec)
    next_liveness = start + liveness_sec
    settle_deadline: float | None = None

    state = read_state(run_dir, agent)
    if state is not None:
        if is_settled_ready(state):
            return ReadyResult("ready", state)
        settle_deadline = min(deadline, clock() + max(0.0, settle_sec))

    while True:
        active_deadline = settle_deadline if (state is not None and settle_deadline is not None) else deadline
        if clock() >= active_deadline:
            return ReadyResult("ready", state) if state is not None else ReadyResult("timeout", None)

        if check_alive is not None and clock() >= next_liveness:
            if not check_alive():
                return ReadyResult("exited", None)
            next_liveness = clock() + liveness_sec
            state = read_state(run_dir, agent)
            if state is not None:
                if is_settled_ready(state):
                    return ReadyResult("ready", state)
                if settle_deadline is None:
                    settle_deadline = min(deadline, clock() + max(0.0, settle_sec))

        active_deadline = settle_deadline if (state is not None and settle_deadline is not None) else deadline
        remaining = active_deadline - clock()
        if remaining <= 0:
            return ReadyResult("ready", state) if state is not None else ReadyResult("timeout", None)

        sleep(max(0.0, min(poll_sec, remaining)))
        state = read_state(run_dir, agent)
        if state is not None:
            if is_settled_ready(state):
                return ReadyResult("ready", state)
            if settle_deadline is None:
                settle_deadline = min(deadline, clock() + max(0.0, settle_sec))


def agent_alive(herdr, name: str) -> bool:
    """Whether herdr still tracks <name>: only an explicit agent_not_found counts as exited."""
    res = herdr.agent_get(name)
    return not (not res.ok and res.error_code == "agent_not_found")


def is_same_snapshot(state: dict | None, before_state: dict | None) -> bool:
    if not isinstance(state, dict) or not isinstance(before_state, dict):
        return False
    cur_seq, prev_seq = _seq(state), _seq(before_state)
    if cur_seq is not None and prev_seq is not None:
        return cur_seq == prev_seq
    return state == before_state


_same_snapshot = is_same_snapshot


def is_active_work_state(state: dict | None) -> bool:
    if not isinstance(state, dict):
        return False
    agent_state = state.get("agent_state")
    return (
        isinstance(agent_state, str)
        and agent_state not in ("", "idle", "error")
        and agent_state not in STARTUP_STATES
    )


_is_active_work_state = is_active_work_state


def prompt_status(
    state: dict | None,
    *,
    before_state: dict | None = None,
    allow_active_state: bool = True,
    min_work_seq: int | None = None,
) -> Literal["missing", "confirm", "working", "error", "idle"]:
    """Classify <state> after submitting a prompt, filtering stale pre-prompt snapshots and startup-only states."""
    if not isinstance(state, dict):
        return "missing"
    if is_same_snapshot(state, before_state):
        return "idle"
    if confirms(state):
        return "confirm"
    if (
        (allow_active_state and is_active_work_state(state))
        or _count_field(state, "pending_input") > _count_field(before_state, "pending_input")
        or _count_field(state, "tasks") > _count_field(before_state, "tasks")
        or _count_field(state, "subagents") > _count_field(before_state, "subagents")
    ):
        return "working"
    if state.get("agent_state") == "error":
        return "error"
    agent_state = state.get("agent_state")
    in_startup = isinstance(agent_state, str) and agent_state in STARTUP_STATES
    if allow_active_state and not in_startup and _has_new_work_seq(state, before_state, min_work_seq=min_work_seq):
        return "working"
    return "idle"


def check_before_retry(
    state: dict | None,
    *,
    before_state: dict | None = None,
    prior_error: bool = False,
    prior_active: bool = False,
    had_sensor: bool = False,
    min_work_seq: int | None = None,
) -> PreRetryCheck:
    """Classify <state> before retrying a stalled prompt, updating prior_error, prior_active, and min_work_seq."""
    prior_error, prior_active, min_work_seq = _advance_prior_flags(
        state,
        before_state=before_state,
        prior_error=prior_error,
        prior_active=prior_active,
        min_work_seq=min_work_seq,
    )
    if confirms(state):
        return PreRetryCheck("confirm", state, prior_error, prior_active, min_work_seq)
    effective_min = 0 if (before_state is None and min_work_seq is None) else min_work_seq
    st = prompt_status(
        state,
        before_state=before_state,
        allow_active_state=not prior_active,
        min_work_seq=effective_min,
    )
    if st == "working":
        outcome: Literal["idle", "working", "confirm", "error", "missing"] = "working"
    elif st == "confirm":
        outcome = "confirm"
    elif st == "error" and not prior_error:
        outcome = "error"
    elif st == "missing" and had_sensor:
        outcome = "missing"
    else:
        outcome = "idle"
    return PreRetryCheck(outcome, state, prior_error, prior_active, min_work_seq)


def confirm_prompt(
    run_dir: Path,
    agent: str,
    *,
    herdr_ok: bool,
    before_state: dict | None = None,
    timeout_sec: float | None = None,
    poll_sec: float = PROMPT_POLL_SEC,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> PromptCheck:
    """Confirm prompt acceptance against new sensor transitions after `herdr agent prompt`."""
    poll_sec = poll_sec if poll_sec > 0 else PROMPT_POLL_SEC
    if timeout_sec is None:
        timeout_sec = PROMPT_CONFIRM_SEC if herdr_ok else PROMPT_STALL_GRACE_SEC
    deadline = clock() + max(0.0, timeout_sec)
    prior_error = isinstance(before_state, dict) and before_state.get("agent_state") == "error"
    prior_active = (not herdr_ok) and is_active_work_state(before_state)
    min_work_seq: int | None = None

    while True:
        state = read_state(run_dir, agent)
        prior_error, prior_active, min_work_seq = _advance_prior_flags(
            state,
            before_state=before_state,
            prior_error=prior_error,
            prior_active=prior_active,
            min_work_seq=min_work_seq,
        )
        effective_min = 0 if (before_state is None and min_work_seq is None) else min_work_seq
        st = prompt_status(
            state,
            before_state=before_state,
            allow_active_state=not prior_active,
            min_work_seq=effective_min,
        )
        if st in ("working", "confirm"):
            return PromptCheck(st, state, min_work_seq)
        if st == "error" and not prior_error:
            return PromptCheck("error", state, min_work_seq)
        remaining = deadline - clock()
        if remaining <= 0:
            if st == "missing" and herdr_ok:
                return PromptCheck("fallback", None, min_work_seq)
            return PromptCheck("stalled", state, min_work_seq)
        sleep(max(0.0, min(poll_sec, remaining)))
