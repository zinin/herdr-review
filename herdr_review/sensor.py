"""The status line of a run's agy agents (`herdr-review sensor`): keep agy's state for the runner, and show the user's
own status line.

agy runs it on every change of its state, several times a second while it works: it uses nothing beyond the standard
library, writes the state before anything else, and never fails."""
from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

CHAIN_TIMEOUT_SEC = 2.0
_NON_WORK_STATES = frozenset({"", "idle", "error", "authenticating", "initializing"})


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _is_work_state(state: dict) -> bool:
    if state.get("confirm") is True:
        return True
    agent_state = state.get("agent_state")
    return isinstance(agent_state, str) and agent_state not in _NON_WORK_STATES


def state_from_payload(text: str) -> dict | None:
    """The fields of agy's status line payload that the runner reads; None for input that is not a JSON object.
    Nothing else of the payload is kept: it also holds the account email and quota."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    agent_state = data.get("agent_state")
    subagents = data.get("subagents")
    cw = data.get("context_window")
    return {
        "agent_state": agent_state if isinstance(agent_state, str) else None,
        "confirm": data.get("tool_confirmation_pending") is True,
        "tasks": _count(data.get("task_count")),
        "pending_input": _count(data.get("pending_input_count")),
        "subagents": sum(1 for s in subagents if isinstance(s, dict) and s.get("status") == "running")
        if isinstance(subagents, list) else 0,
        "context_window": _count(cw.get("context_window_size")) if isinstance(cw, dict) else 0,
    }


def _started() -> int:
    """When this run of the sensor started, the order of overlapping runs: on Linux the kernel's start time of the
    process, with the pid for runs of one clock tick, so a run slow to reach its code keeps its place; elsewhere
    time.monotonic_ns."""
    try:
        with open("/proc/self/stat", encoding="ascii", errors="replace") as f:
            ticks = int(f.read().rsplit(")", 1)[1].split()[19])      # field 22, after the command's name
    except (OSError, IndexError, ValueError):
        return time.monotonic_ns()
    return ticks << 32 | os.getpid()


def _stored_doc(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _int_field(doc: dict | None, key: str) -> int | None:
    if not isinstance(doc, dict):
        return None
    val = doc.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def write_state(path: Path, state: dict, seq: int) -> None:
    """Write <state> to <path> atomically, readable by its owner only, unless a run of the sensor that started later
    wrote it already: runs overlap, and <seq> is when this one started (_started). Carries forward `last_work_seq`
    across subsequent idle writes and preserves late-arriving work evidence even when a newer idle write won the race.
    Only the file's own directory is made: a run directory removed meanwhile stays removed."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    lock = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stored_doc = _stored_doc(path)
        stored_seq = _int_field(stored_doc, "seq")
        prev_work_seq = _int_field(stored_doc, "last_work_seq")
        if prev_work_seq is None and stored_doc is not None and _is_work_state(stored_doc) and stored_seq is not None:
            prev_work_seq = stored_seq
        incoming_work_seq = seq if _is_work_state(state) else None
        last_work_seq = prev_work_seq
        if incoming_work_seq is not None and (last_work_seq is None or incoming_work_seq > last_work_seq):
            last_work_seq = incoming_work_seq

        if stored_seq is not None and stored_seq > seq:
            if last_work_seq == prev_work_seq:
                return
            document = {**stored_doc, "last_work_seq": last_work_seq}
        else:
            document = {**state, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "seq": seq}
            if last_work_seq is not None:
                document["last_work_seq"] = last_work_seq
            else:
                document.pop("last_work_seq", None)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(document))
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    finally:
        os.close(lock)


def chained_line(command: str, payload: str, timeout: float) -> str:
    """The first line that the user's own status line, <command>, prints for <payload>; "" when it fails, takes longer
    than <timeout> or prints nothing."""
    try:
        proc = subprocess.Popen(["sh", "-c", command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return ""
    try:
        out, _ = proc.communicate(payload.encode("utf-8", "replace"), timeout=timeout)
    except subprocess.TimeoutExpired:
        # A child of the shell can hold the pipe after the shell is gone: the whole group goes.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            proc.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        return ""
    if proc.returncode != 0:
        return ""
    return next((line for line in out.decode("utf-8", "replace").splitlines() if line.strip()), "")


def main(argv: list[str], stdin=None, stdout=None, chain_timeout: float = CHAIN_TIMEOUT_SEC) -> int:
    """`herdr-review sensor STATE_PATH [--chain COMMAND]`. Always 0: agy would only show an error."""
    started = _started()
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    try:
        # UTF-8 whatever the locale says: its encoding, strict, would lose the whole payload over one byte.
        raw = getattr(stdin, "buffer", None)
        payload = raw.read().decode("utf-8", "replace") if raw is not None else stdin.read()
        state = state_from_payload(payload)
        if argv and state is not None:
            try:
                write_state(Path(argv[0]), state, started)
            except OSError:
                pass
        if len(argv) > 2 and argv[1] == "--chain":
            line = chained_line(argv[2], payload, chain_timeout)
            if line:
                out = getattr(stdout, "buffer", None)
                if out is not None:         # UTF-8 too: a locale that cannot encode the line would print nothing
                    out.write((line + "\n").encode("utf-8", "replace"))
                    out.flush()
                else:
                    stdout.write(line + "\n")
    except Exception:       # a status line must never fail
        pass
    return 0
