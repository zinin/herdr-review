"""Read-only run artifact discovery, hardened file reading, and report formatting."""
from __future__ import annotations

from contextlib import contextmanager
import copy
import errno
import os
import re
import stat
from pathlib import Path
from typing import Iterator, Mapping, Sequence

from .gitutil import status_paths
from .pool import RunnerError
from .session import SessionError, spec_for
from .status import RunStatus, _parse_iso

MAX_ARTIFACT_BYTES: int = 1_048_576
TRUNCATION_MARKER: str = f"[truncated at {MAX_ARTIFACT_BYTES} bytes]"

_FIX_REPORT_RE = re.compile(r"^fix-(auto|[0-9]+)-report\.md$")
_FIX_TASK_RE = re.compile(r"^fix-(auto|[0-9]+)\.md$")
_FIX_ID_RE = re.compile(r"^(?:auto|[0-9]+)$")
_FILES_CHANGED_RE = re.compile(r"(?m)^## Files changed during the review[ \t]*\r?$")
_PLAN_COPY_SEP = " (a copy of "
_DECISIONS_LOG_MARKER = "**Decision log ("
_SIMPLE_ARTIFACTS: dict[str, str] = {
    "report": "report.md",
    "issues": "issues.md",
    "decisions": "decisions.md",
    "handoff": "handoff.md",
}
_STAGED_DOC_ROLES: tuple[str, ...] = ("design", "context", "instructions")
_KNOWN_DOC_ROLES: tuple[str, ...] = ("plan", "design", "draft", "context", "instructions")


def _utf8_lead_len(byte: int) -> int:
    if byte < 0x80:
        return 1
    if (byte & 0xE0) == 0xC0:
        return 2
    if (byte & 0xF0) == 0xE0:
        return 3
    if (byte & 0xF8) == 0xF0:
        return 4
    return 1


def _decode_bounded(raw: bytes, limit: int = MAX_ARTIFACT_BYTES) -> tuple[str, bool]:
    """Decode bytes bounded to <limit>, trimming any trailing split UTF-8 multi-byte sequence."""
    if len(raw) <= limit:
        return raw.decode("utf-8", errors="replace"), False
    chunk = raw[:limit]
    n = len(chunk)
    for idx in range(n - 1, max(n - 4, -1), -1):
        b = chunk[idx]
        if (b & 0xC0) != 0x80:
            if _utf8_lead_len(b) > n - idx:
                chunk = chunk[:idx]
            break
    return chunk.decode("utf-8", errors="replace"), True


def _is_safe_part(part: str) -> bool:
    return bool(part) and "/" not in part and "\\" not in part and "\x00" not in part and part not in (".", "..")


@contextmanager
def _open_safe_dir(run_root: Path, *parts: str) -> Iterator[int | None]:
    """Open resolved <run_root> and walk subdirectories step-by-step via dir_fd without following symlinks."""
    if any(not _is_safe_part(part) for part in parts):
        yield None
        return
    root = Path(run_root).resolve()
    cur = root
    try:
        dfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as e:
        if e.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            yield None
            return
        raise RunnerError(f"cannot open {root}: {e}") from e
    try:
        step_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        for part in parts:
            cur = cur / part
            try:
                next_fd = os.open(part, step_flags, dir_fd=dfd)
            except OSError as e:
                if e.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    os.close(dfd)
                    dfd = -1
                    yield None
                    return
                raise RunnerError(f"cannot open {cur}: {e}") from e
            prev_fd = dfd
            dfd = next_fd
            os.close(prev_fd)
        yield dfd
    finally:
        if dfd >= 0:
            os.close(dfd)


def _list_regular_files(run_root: Path, *subdir_parts: str) -> list[str]:
    root = Path(run_root).resolve()
    names: list[str] = []
    with _open_safe_dir(root, *subdir_parts) as dfd:
        if dfd is None:
            return []
        target = root.joinpath(*subdir_parts) if subdir_parts else root
        try:
            with os.scandir(dfd) as it:
                for entry in it:
                    if not _is_safe_part(entry.name):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_file(follow_symlinks=False):
                            names.append(entry.name)
                    except (FileNotFoundError, NotADirectoryError):
                        continue
        except (FileNotFoundError, NotADirectoryError):
            return []
        except OSError as e:
            raise RunnerError(f"cannot list {target}: {e}") from e
    return sorted(names)


def _read_run_file(run_root: Path, *parts: str) -> tuple[str, bool] | None:
    """Safely read a regular non-symlink file inside <run_root>, bounded to MAX_ARTIFACT_BYTES."""
    if not parts or any(not _is_safe_part(p) for p in parts):
        return None
    root = Path(run_root).resolve()
    candidate = root.joinpath(*parts)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        with _open_safe_dir(root, *parts[:-1]) as dfd:
            if dfd is None:
                return None
            try:
                fd = os.open(parts[-1], flags, dir_fd=dfd)
            except OSError as e:
                if e.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EISDIR, errno.ENXIO, errno.EOPNOTSUPP):
                    return None
                raise RunnerError(f"cannot open {candidate}: {e}") from e
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                return None
            with os.fdopen(fd, "rb") as f:
                fd = -1
                raw = f.read(MAX_ARTIFACT_BYTES + 1)
        except OSError as e:
            raise RunnerError(f"cannot read {candidate}: {e}") from e
    finally:
        if fd >= 0:
            os.close(fd)
    return _decode_bounded(raw)


def _text_stats(text: str) -> tuple[int, int]:
    return len(text.encode("utf-8")), len(text.splitlines())


def _fix_sort_key(fix_id: str) -> tuple[int, int, str]:
    if fix_id == "auto":
        return (0, 0, "")
    return (1, int(fix_id), fix_id)


def _extract_fix_task_head(text: str) -> str:
    match = _FILES_CHANGED_RE.search(text)
    if match is None:
        return text
    return text[: match.start()].rstrip()


def _read_fix_task(run_root: Path, filename: str) -> tuple[str, bool] | None:
    res = _read_run_file(run_root, filename)
    if res is None:
        return None
    text, raw_truncated = res
    head = _extract_fix_task_head(text)
    if raw_truncated and _FILES_CHANGED_RE.search(text) is None:
        return head, True
    return head, False


def _find_staged_doc(run_root: Path, role: str) -> str | None:
    prefix = f"{role}."
    for name in _list_regular_files(run_root, "docs"):
        if name == role or name.startswith(prefix):
            return name
    return None


def _plan_filename(run_root: Path, run_json: Mapping | None) -> str | None:
    files = _list_regular_files(run_root, "plan")
    if not files:
        return None
    if isinstance(run_json, Mapping):
        plan_val = run_json.get("plan")
        if isinstance(plan_val, str) and plan_val.strip():
            prefix = plan_val.split(_PLAN_COPY_SEP, 1)[0].strip()
            if prefix:
                preferred = Path(prefix).name
                if preferred in files:
                    return preferred
    return files[0]


def _plan_location(run_root: Path, run_json: Mapping | None) -> tuple[tuple[str, ...], str] | None:
    plan_name = _plan_filename(run_root, run_json)
    if plan_name is not None:
        return ("plan", plan_name), plan_name
    staged_plan = _find_staged_doc(run_root, "plan")
    if staged_plan is not None:
        return ("docs", staged_plan), staged_plan
    return None


def _sanitize_docs(run_json: Mapping | None) -> dict[str, dict[str, str | bool | None]] | None:
    if not isinstance(run_json, Mapping):
        return None
    raw_docs = run_json.get("docs")
    if not isinstance(raw_docs, Mapping):
        return None
    sanitized: dict[str, dict[str, str | bool | None]] = {}
    for role in _KNOWN_DOC_ROLES:
        entry = raw_docs.get(role)
        if not isinstance(entry, Mapping):
            continue
        original = entry.get("original")
        canonical = entry.get("canonical")
        sanitized[role] = {
            "original": original if isinstance(original, str) else None,
            "canonical": canonical if isinstance(canonical, str) else None,
            "staged": bool(entry.get("staged")),
        }
    return sanitized


def _caller_is_run_tab(status: RunStatus, caller_tab: str | None, same_session: bool) -> bool:
    if not same_session or not isinstance(caller_tab, str) or not caller_tab.strip():
        return False
    orch = status.data.get("orchestrator")
    if isinstance(orch, Mapping) and orch.get("tab") == caller_tab:
        return True
    agents = status.data.get("agents")
    if isinstance(agents, Mapping):
        for agent in agents.values():
            if isinstance(agent, Mapping) and agent.get("tab") == caller_tab:
                return True
    return False


def _decisions_expected(run_root: Path) -> bool:
    res = _read_run_file(run_root, "orchestrator.md")
    return res is not None and _DECISIONS_LOG_MARKER in res[0]


def _uncommitted_paths(run_json: Mapping | None) -> list[str]:
    if not isinstance(run_json, Mapping):
        return []
    raw = run_json.get("uncommitted")
    if not isinstance(raw, list):
        return []
    seen: dict[str, None] = {}
    for line in raw:
        if not isinstance(line, str) or len(line) < 4:
            continue
        for path in status_paths(line):
            if path:
                seen.setdefault(path, None)
    return list(seen)


def _reviewer_meta(status: RunStatus) -> dict[str, dict]:
    meta: dict[str, dict] = {}
    agents = status.data.get("agents")
    if not isinstance(agents, Mapping):
        return {}
    for agent in agents.values():
        if not isinstance(agent, Mapping) or agent.get("role") != "reviewer":
            continue
        profile = agent.get("profile")
        if isinstance(profile, str) and profile:
            state = agent.get("state")
            meta[profile] = {
                "state": state if isinstance(state, str) else None,
                "result_ok": bool(agent.get("result_ok")),
                "collected": state == "collected",
            }
    return meta


def _discover_fix_files(run_root: Path, pattern: re.Pattern[str]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for name in _list_regular_files(run_root):
        match = pattern.fullmatch(name)
        if match is not None:
            found.append((match.group(1), name))
    found.sort(key=lambda pair: _fix_sort_key(pair[0]))
    return found


def _ordered_review_files(run_root: Path, run_json: Mapping | None) -> list[tuple[str, str]]:
    available: dict[str, str] = {}
    for name in _list_regular_files(run_root, "reviews"):
        if not name.endswith(".md"):
            continue
        profile = name[:-3]
        if _is_safe_part(profile):
            available[profile] = name
    ordered: list[str] = []
    seen: set[str] = set()
    if isinstance(run_json, Mapping):
        raw_reviewers = run_json.get("reviewers")
        if isinstance(raw_reviewers, list):
            for spec in raw_reviewers:
                if not isinstance(spec, Mapping):
                    continue
                profile = spec.get("profile")
                if isinstance(profile, str) and profile in available and profile not in seen:
                    ordered.append(profile)
                    seen.add(profile)
    for profile in sorted(available):
        if profile not in seen:
            ordered.append(profile)
            seen.add(profile)
    return [(profile, available[profile]) for profile in ordered]


def _run_kind_of(run_json: Mapping | None) -> str:
    if run_json is None:
        return "review"
    try:
        return spec_for(run_json).kind
    except SessionError as e:
        raise RunnerError(str(e)) from e


def _normalized_tab_title(run_json: Mapping | None, status_data: Mapping | None) -> str | None:
    rj = run_json if isinstance(run_json, Mapping) else {}
    sd = status_data if isinstance(status_data, Mapping) else {}
    for candidate in (rj.get("tab_title"), sd.get("tab_title")):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _parse_iso_timestamp(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        dt = _parse_iso(text)
        if dt.tzinfo is None or dt.utcoffset() is None:
            return None
        return dt.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _status_mtime(run_dir: Path) -> float:
    try:
        return (Path(run_dir) / "status.json").stat().st_mtime
    except OSError:
        return 0.0


def _activity_sort_key(run_dir: Path, status: RunStatus) -> tuple[float, float, float]:
    """Sort key for candidate activity: (finished_at or started_at, started_at, status.json mtime)."""
    mtime = _status_mtime(run_dir)
    data = status.data if isinstance(status.data, Mapping) else {}
    raw_finished = data.get("finished_at")
    raw_started = data.get("started_at")
    has_finished = raw_finished is not None and not (isinstance(raw_finished, str) and not raw_finished.strip())
    raw_activity = raw_finished if has_finished else raw_started
    activity_ts = _parse_iso_timestamp(raw_activity)
    started_ts = _parse_iso_timestamp(raw_started)
    return (
        activity_ts if activity_ts is not None else mtime,
        started_ts if started_ts is not None else mtime,
        mtime,
    )


def candidate_summary(run_dir: Path, status: RunStatus, run_json: Mapping | None) -> dict:
    """Build a compact candidate descriptor for ambiguous `report --kind any` output."""
    run_root = Path(run_dir).resolve()
    sd = status.data if isinstance(status.data, Mapping) else {}
    rj = run_json if isinstance(run_json, Mapping) else {}
    run_kind = _run_kind_of(run_json if run_json is not None else sd)
    commits = sd.get("commits")
    run_id = sd.get("run_id") if sd.get("run_id") is not None else rj.get("run_id")
    branch = sd.get("branch") if sd.get("branch") is not None else rj.get("branch")
    return {
        "run_kind": run_kind,
        "run_id": run_id,
        "run_dir": str(run_root),
        "tab_title": _normalized_tab_title(run_json, sd),
        "phase": sd.get("phase"),
        "started_at": sd.get("started_at"),
        "finished_at": sd.get("finished_at"),
        "closed_at": sd.get("closed_at"),
        "branch": branch,
        "commits_count": len(commits) if isinstance(commits, list) else 0,
    }


def select_any_candidate(
    candidates: Sequence[tuple[Path, RunStatus, Mapping | None]],
) -> tuple[Path | None, list[dict]]:
    """Select an unambiguous review/delegate candidate or return newest-first summaries when ambiguous."""
    if not candidates:
        return None, []
    unclosed = [c for c in candidates if c[1].data.get("closed_at") is None]
    if len(unclosed) == 1:
        return Path(unclosed[0][0]).resolve(), []
    if len(unclosed) > 1:
        ranked = sorted(unclosed, key=lambda c: _activity_sort_key(c[0], c[1]), reverse=True)
        return None, [candidate_summary(run_dir, st, rj) for run_dir, st, rj in ranked]
    best = max(candidates, key=lambda c: _activity_sort_key(c[0], c[1]))
    return Path(best[0]).resolve(), []


def format_ambiguous_error(candidates: Sequence[Mapping]) -> str:
    """Format a human-readable stderr message listing ambiguous unclosed candidates."""
    lines = ["ambiguous runs: multiple unclosed runs exist for this workspace:"]
    for c in candidates:
        run_kind = c.get("run_kind") or "?"
        run_id = c.get("run_id") or "?"
        tab_title = c.get("tab_title")
        phase = c.get("phase") or "?"
        run_dir = c.get("run_dir") or "?"
        title_part = f" [{tab_title}]" if isinstance(tab_title, str) and tab_title else ""
        lines.append(f"  - {run_kind} {run_id}{title_part} (phase: {phase}) — {run_dir}")
    lines.append("pass --kind review, --kind delegate, or --run <dir> to select one")
    return "\n".join(lines)


def _index_entry(name: str, text: str) -> dict:
    size, lines = _text_stats(text)
    return {"name": name, "bytes": size, "lines": lines}


def build_report_index(
    run_dir: Path,
    status: RunStatus,
    run_json: Mapping | None,
    *,
    caller_tab: str | None = None,
    same_session: bool = False,
) -> dict:
    """Build compact run metadata and artifact index without exposing run.json internals."""
    run_root = Path(run_dir).resolve()
    run_kind = _run_kind_of(run_json)
    out = copy.deepcopy(status.data)
    agents = out.get("agents")
    if isinstance(agents, dict):
        for agent in agents.values():
            if isinstance(agent, dict):
                agent.pop("codex_pane_baseline", None)
                agent.pop("codex_pane_baseline_generation", None)
    rj = run_json if isinstance(run_json, Mapping) else {}
    raw_uncommitted = rj.get("uncommitted")
    merge_base = out.get("merge_base")
    if not merge_base:
        merge_base = rj.get("merge_base")
    tab_title = _normalized_tab_title(run_json, out)

    out["run_dir"] = str(run_root)
    out["run_kind"] = run_kind
    out["tab_title"] = tab_title
    out["scope"] = rj.get("scope")
    out["head"] = rj.get("head")
    out["merge_base"] = merge_base if merge_base else None
    out["description"] = rj.get("description")
    out["plan"] = rj.get("plan")
    out["mode"] = out.get("mode") or rj.get("mode") or None
    out["skill"] = out.get("skill") or rj.get("skill") or None
    out["docs"] = _sanitize_docs(run_json)
    out["uncommitted"] = list(raw_uncommitted) if isinstance(raw_uncommitted, list) else None
    out["uncommitted_paths"] = _uncommitted_paths(run_json)
    out["close_agents_on_finish"] = rj.get("close_agents_on_finish")
    out["decisions_expected"] = _decisions_expected(run_root)
    out["caller_is_run_tab"] = _caller_is_run_tab(status, caller_tab, same_session)

    artifacts: dict[str, object] = {}
    for key, filename in _SIMPLE_ARTIFACTS.items():
        res = _read_run_file(run_root, filename)
        artifacts[key] = _index_entry(filename, res[0]) if res is not None else None

    plan_loc = _plan_location(run_root, run_json)
    if plan_loc is not None:
        plan_parts, plan_name = plan_loc
        plan_res = _read_run_file(run_root, *plan_parts)
        artifacts["plan"] = _index_entry(plan_name, plan_res[0]) if plan_res is not None else None
    else:
        artifacts["plan"] = None

    for role in _STAGED_DOC_ROLES:
        staged_name = _find_staged_doc(run_root, role)
        if staged_name is not None:
            doc_res = _read_run_file(run_root, "docs", staged_name)
            artifacts[role] = _index_entry(staged_name, doc_res[0]) if doc_res is not None else None
        else:
            artifacts[role] = None

    fix_reports: list[dict] = []
    for fix_id, filename in _discover_fix_files(run_root, _FIX_REPORT_RE):
        res = _read_run_file(run_root, filename)
        if res is None:
            continue
        size, lines = _text_stats(res[0])
        fix_reports.append({"id": fix_id, "name": filename, "bytes": size, "lines": lines})
    artifacts["fix_reports"] = fix_reports

    fix_tasks: list[dict] = []
    for fix_id, filename in _discover_fix_files(run_root, _FIX_TASK_RE):
        res = _read_fix_task(run_root, filename)
        if res is None:
            continue
        size, lines = _text_stats(res[0])
        fix_tasks.append({"id": fix_id, "name": filename, "bytes": size, "lines": lines})
    artifacts["fix_tasks"] = fix_tasks

    meta_by_profile = _reviewer_meta(status)
    reviews: list[dict] = []
    for profile, filename in _ordered_review_files(run_root, run_json):
        res = _read_run_file(run_root, "reviews", filename)
        if res is None:
            continue
        meta = meta_by_profile.get(profile, {"state": None, "result_ok": False, "collected": False})
        size, lines = _text_stats(res[0])
        reviews.append(
            {
                "profile": profile,
                "name": filename,
                "state": meta["state"],
                "result_ok": meta["result_ok"],
                "collected": meta["collected"],
                "bytes": size,
                "lines": lines,
            }
        )
    artifacts["reviews"] = reviews
    out["artifacts"] = artifacts
    return out


def read_artifact(run_dir: Path, status: RunStatus, run_json: Mapping | None, selector: str) -> dict:
    """Read one artifact or multi-item artifact group by selector."""
    del status
    run_root = Path(run_dir).resolve()

    if selector in _SIMPLE_ARTIFACTS:
        filename = _SIMPLE_ARTIFACTS[selector]
        res = _read_run_file(run_root, filename)
        if res is None:
            raise RunnerError(f"artifact '{selector}' ({filename}) not found in {run_root}")
        content, truncated = res
        return {
            "run_dir": str(run_root),
            "artifact": selector,
            "name": filename,
            "content": content,
            "truncated": truncated,
        }

    if selector == "plan":
        plan_loc = _plan_location(run_root, run_json)
        if plan_loc is None:
            raise RunnerError(f"artifact 'plan' not found in {run_root}")
        plan_parts, plan_name = plan_loc
        res = _read_run_file(run_root, *plan_parts)
        if res is None:
            raise RunnerError(f"artifact 'plan' not found in {run_root}")
        content, truncated = res
        return {
            "run_dir": str(run_root),
            "artifact": "plan",
            "name": plan_name,
            "content": content,
            "truncated": truncated,
        }

    if selector in _STAGED_DOC_ROLES:
        staged_name = _find_staged_doc(run_root, selector)
        res = _read_run_file(run_root, "docs", staged_name) if staged_name is not None else None
        if staged_name is None or res is None:
            raise RunnerError(f"artifact '{selector}' not found in {run_root}")
        content, truncated = res
        return {
            "run_dir": str(run_root),
            "artifact": selector,
            "name": staged_name,
            "content": content,
            "truncated": truncated,
        }

    if selector == "fix-reports":
        items: list[dict] = []
        for fix_id, filename in _discover_fix_files(run_root, _FIX_REPORT_RE):
            res = _read_run_file(run_root, filename)
            if res is None:
                continue
            content, truncated = res
            items.append({"id": fix_id, "name": filename, "content": content, "truncated": truncated})
        if not items:
            raise RunnerError(f"no fix reports found in {run_root}")
        return {"run_dir": str(run_root), "artifact": "fix-reports", "items": items}

    if selector.startswith("fix-report:"):
        fix_id = selector[len("fix-report:") :]
        if not _FIX_ID_RE.fullmatch(fix_id):
            raise RunnerError(f"invalid fix-report selector {selector!r} (expected 'auto' or digits)")
        filename = f"fix-{fix_id}-report.md"
        res = _read_run_file(run_root, filename)
        if res is None:
            raise RunnerError(f"artifact '{selector}' ({filename}) not found in {run_root}")
        content, truncated = res
        return {
            "run_dir": str(run_root),
            "artifact": selector,
            "name": filename,
            "content": content,
            "truncated": truncated,
        }

    if selector == "fix-tasks":
        items = []
        for fix_id, filename in _discover_fix_files(run_root, _FIX_TASK_RE):
            res = _read_fix_task(run_root, filename)
            if res is None:
                continue
            content, truncated = res
            items.append({"id": fix_id, "name": filename, "content": content, "truncated": truncated})
        if not items:
            raise RunnerError(f"no fix tasks found in {run_root}")
        return {"run_dir": str(run_root), "artifact": "fix-tasks", "items": items}

    if selector.startswith("fix-task:"):
        fix_id = selector[len("fix-task:") :]
        if not _FIX_ID_RE.fullmatch(fix_id):
            raise RunnerError(f"invalid fix-task selector {selector!r} (expected 'auto' or digits)")
        filename = f"fix-{fix_id}.md"
        res = _read_fix_task(run_root, filename)
        if res is None:
            raise RunnerError(f"artifact '{selector}' ({filename}) not found in {run_root}")
        content, truncated = res
        return {
            "run_dir": str(run_root),
            "artifact": selector,
            "name": filename,
            "content": content,
            "truncated": truncated,
        }

    raise RunnerError(
        f"unknown artifact selector {selector!r} "
        "(expected: report, issues, decisions, handoff, plan, design, context, instructions, "
        "fix-reports, fix-report:<id>, fix-tasks, fix-task:<id>)"
    )


def read_reviews(
    run_dir: Path,
    status: RunStatus,
    run_json: Mapping | None,
    profiles: Sequence[str],
) -> dict:
    """Read one or more reviewer outputs by profile name, deduplicating while preserving order."""
    run_root = Path(run_dir).resolve()
    ordered = list(dict.fromkeys(profiles))
    if not ordered:
        raise RunnerError("at least one reviewer profile is required")
    for profile in ordered:
        if not isinstance(profile, str) or not _is_safe_part(profile):
            raise RunnerError(f"invalid reviewer profile name {profile!r}")

    meta_by_profile = _reviewer_meta(status)
    reviews_out: dict[str, dict] = {}
    for profile in ordered:
        filename = f"{profile}.md"
        res = _read_run_file(run_root, "reviews", filename)
        if res is None:
            available = [p for p, _ in _ordered_review_files(run_root, run_json)]
            avail_text = ", ".join(available) if available else "none"
            raise RunnerError(f"review for profile '{profile}' not found in {run_root} (available: {avail_text})")
        content, truncated = res
        meta = meta_by_profile.get(profile, {"state": None, "result_ok": False, "collected": False})
        reviews_out[profile] = {
            "path": str(run_root / "reviews" / filename),
            "state": meta["state"],
            "result_ok": meta["result_ok"],
            "collected": meta["collected"],
            "content": content,
            "truncated": truncated,
        }
    return {"run_dir": str(run_root), "reviews": reviews_out}


def _format_body(content: str, truncated: bool) -> str:
    body = content
    if body and not body.endswith("\n"):
        body += "\n"
    if truncated:
        body += TRUNCATION_MARKER + "\n"
    return body


def format_default_text(run_dir: Path, status: RunStatus, run_json: Mapping | None) -> str:
    """Render default plain-text report output (report.md verbatim, or Russian fallback)."""
    del run_json
    run_root = Path(run_dir).resolve()
    res = _read_run_file(run_root, "report.md")
    if res is not None:
        content, truncated = res
        if content.strip():
            return _format_body(content, truncated)
    lines = [
        f"run {status.data.get('run_id')}  phase: {status.data.get('phase')} — report.md ещё не создан",
        f"dir: {run_root}",
    ]
    abort_reason = status.data.get("abort_reason")
    if abort_reason:
        lines.append(f"abort_reason: {abort_reason}")
    return "\n".join(lines) + "\n"


def format_artifact_text(payload: Mapping) -> str:
    """Format a read_artifact() payload as plain text."""
    if "items" in payload:
        blocks = [
            f"--- {item['name']} ---\n{_format_body(item['content'], bool(item.get('truncated')))}"
            for item in payload["items"]
        ]
        return "\n".join(blocks)
    return _format_body(payload["content"], bool(payload.get("truncated")))


def format_reviews_text(payload: Mapping) -> str:
    """Format a read_reviews() payload as plain text."""
    reviews: Mapping = payload.get("reviews") or {}
    if not reviews:
        return ""
    if len(reviews) == 1:
        entry = next(iter(reviews.values()))
        return _format_body(entry["content"], bool(entry.get("truncated")))
    blocks = [
        f"--- review: {profile} ---\n{_format_body(entry['content'], bool(entry.get('truncated')))}"
        for profile, entry in reviews.items()
    ]
    return "\n".join(blocks)
