"""Shared run setup, workspace resolution, staging, atomic symlinks, and single-tab agent startup."""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import secrets
import shutil
import string
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence

from . import agy, gitutil
from .config import Config, is_secretish
from .dialogs import MCP_UNCHECKED, mcp_check, resolve_startup_dialog, screen_changed_materially
from .herdr import Herdr, HerdrResult, response_id
from .kinds import OPENCODE_CONFIG_NAME, opencode_config, startup_args
from .status import RunStatus

RUN_ID_ALPHABET = string.ascii_lowercase + string.digits
SINGLE_TAB_TITLE_MAX: int = 24
MULTI_TAB_TITLE_MAX: int = 18
KNOWN_TAB_SUFFIXES: tuple[str, ...] = ("", " ⏳", " ✓", " ✗", " ❓")

_GENERIC_STEMS = {
    "plan", "design", "spec", "draft", "readme", "notes", "context", "instructions", "untitled",
}
_GENERIC_BRANCHES = {"master", "main", "develop", "dev", "head"}
_BRANCH_PREFIX_RE = re.compile(r"^(?:feat|feature|fix|bugfix|hotfix|chore|refactor|docs|task|wip)/", re.I)
_DATE_PREFIX_RE = re.compile(r"^(?:\d{4}-\d{2}-\d{2}-|\d{8}-)")
_ROLE_SUFFIX_RE = re.compile(r"(?:-(?:implementation-plan|plan|design|spec|draft|notes))+$", re.I)
_STATUS_EMOJI_RE = re.compile(r"[⏳✓✗❓\ufe0f]")


class SessionError(Exception):
    pass


@dataclass(frozen=True)
class RunKindSpec:
    kind: str
    id_prefix: str
    tab_prefix: str
    latest_name: str
    phases: tuple[str, ...]
    closable_phases: tuple[str, ...]
    interactive_opencode: bool
    auto_close_allowed: bool


RUN_KINDS: dict[str, RunKindSpec] = {
    "review": RunKindSpec(
        kind="review",
        id_prefix="hr",
        tab_prefix="rv",
        latest_name="latest",
        phases=("starting", "reviewing", "aggregating", "fixing", "disputed", "finished", "aborted"),
        closable_phases=("finished", "aborted"),
        interactive_opencode=False,
        auto_close_allowed=True,
    ),
    "design-review": RunKindSpec(
        kind="design-review",
        id_prefix="dr",
        tab_prefix="dr",
        latest_name="latest-design-review",
        phases=("starting", "reviewing", "aggregating", "disputed", "finished", "aborted"),
        closable_phases=("finished", "aborted"),
        interactive_opencode=False,
        auto_close_allowed=True,
    ),
    "delegate": RunKindSpec(
        kind="delegate",
        id_prefix="dl",
        tab_prefix="dl",
        latest_name="latest-delegate",
        phases=("starting", "delegated", "finished", "failed", "aborted"),
        closable_phases=("finished", "failed", "aborted"),
        interactive_opencode=True,
        auto_close_allowed=False,
    ),
}

_UNFINISHED_PREFIX: dict[str, str] = {
    "review": "another code review is not finished",
    "design-review": "another design-review is not finished",
    "delegate": "a delegation is still running",
}


def spec_for(kind_or_run: str | Mapping | None) -> RunKindSpec:
    """Return the RunKindSpec for a kind name or run.json mapping; missing/None defaults to 'review'."""
    if kind_or_run is None:
        kind: object = "review"
    elif isinstance(kind_or_run, Mapping):
        raw = kind_or_run.get("run_kind")
        kind = "review" if raw is None else raw
    else:
        kind = kind_or_run
    if not isinstance(kind, str) or kind not in RUN_KINDS:
        raise SessionError(f"unknown run kind {kind!r} (expected one of: {', '.join(RUN_KINDS)})")
    return RUN_KINDS[kind]


def title_max_len(run_kind: str, multi_model: bool = True) -> int:
    """Maximum length of the semantic title segment for <run_kind>."""
    if run_kind == "delegate" or (run_kind == "design-review" and not multi_model):
        return SINGLE_TAB_TITLE_MAX
    return MULTI_TAB_TITLE_MAX


def matches_herdr_session(run_json: Mapping | None, environ: Mapping[str, str]) -> bool:
    """Whether <environ> proves the caller is in the exact herdr session recorded in run.json."""
    if not isinstance(run_json, Mapping):
        return False
    raw_socket = run_json.get("herdr_socket_path")
    raw_session = run_json.get("herdr_session")
    socket = raw_socket if isinstance(raw_socket, str) and raw_socket else None
    session = raw_session if isinstance(raw_session, str) and raw_session else None
    if not socket and not session:
        return False
    if socket:
        if environ.get("HERDR_SOCKET_PATH") != socket:
            return False
        if session and environ.get("HERDR_SESSION") and environ.get("HERDR_SESSION") != session:
            return False
        return True
    return environ.get("HERDR_SESSION") == session


def strip_tab_suffix(label: str) -> str:
    """Strip a known trailing herdr-review status suffix from a tab label."""
    for suffix in KNOWN_TAB_SUFFIXES:
        if suffix and label.endswith(suffix):
            return label[:-len(suffix)]
    return label


def _strip_trailing_punct(s: str) -> str:
    end = len(s)
    while end > 0 and (s[end - 1].isspace() or unicodedata.category(s[end - 1]).startswith("P")):
        end -= 1
    return s[:end]


def _trim_title(s: str, max_len: int) -> str:
    if max_len <= 0:
        return ""
    if len(s) <= max_len:
        return s
    window = s[: max_len + 1]
    cut = -1
    for idx in range(len(window) - 1, -1, -1):
        if window[idx].isspace() or window[idx] == "-":
            cut = idx
            break
    if cut > 0:
        candidate = _strip_trailing_punct(s[:cut])
        if len(candidate) * 5 >= max_len * 3:
            return candidate
    return _strip_trailing_punct(s[:max_len])


def sanitize_tab_title(raw: str | None, *, max_len: int) -> str | None:
    """Normalize a candidate tab title: strip control chars, ':', and status emojis; trim to <max_len>."""
    if not isinstance(raw, str) or not raw or max_len <= 0:
        return None
    cleaned = "".join(
        " " if (ch == ":" or unicodedata.category(ch) == "Cc") else ch
        for ch in raw
    )
    cleaned = _STATUS_EMOJI_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not any(ch.isalnum() for ch in cleaned):
        return None
    if len(cleaned) > max_len:
        cleaned = _trim_title(cleaned, max_len)
    if not cleaned or not any(ch.isalnum() for ch in cleaned):
        return None
    return cleaned


def _stem_title(path: str | Path | None) -> str | None:
    if not path:
        return None
    if isinstance(path, str):
        text = path.strip()
        if not text:
            return None
        stem = Path(text).stem
    elif isinstance(path, Path):
        stem = path.stem
    else:
        return None
    if not stem or stem.lower().startswith("herdr-review-"):
        return None
    stem = _DATE_PREFIX_RE.sub("", stem)
    stem = _ROLE_SUFFIX_RE.sub("", stem)
    stem = stem.strip(" -_")
    if not stem or stem.lower() in _GENERIC_STEMS:
        return None
    return stem


def file_backed_plan_path(plan_path: str | Path | None, workdir: Path) -> Path | None:
    if not plan_path:
        return None
    text = str(plan_path).strip()
    if not text or "\n" in text or "\r" in text or text == "(not provided)":
        return None
    try:
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            candidate = Path(workdir) / candidate
        if candidate.is_file():
            return candidate
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def _branch_title(branch: str | None) -> str | None:
    if not isinstance(branch, str):
        return None
    name = branch.strip()
    if not name or name.lower() in _GENERIC_BRANCHES:
        return None
    name = _BRANCH_PREFIX_RE.sub("", name)
    name = name.replace("/", "-").strip(" -")
    if not name or name.lower() in _GENERIC_BRANCHES:
        return None
    return name


def _description_title(description: str | None) -> str | None:
    if not isinstance(description, str):
        return None
    text = description.strip()
    if not text or text.lower() == "(not provided)":
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and any(ch.isalnum() for ch in stripped):
            return stripped
    return None


def derive_tab_title(
    run_kind: str,
    *,
    explicit_title: str | None = None,
    plan_path: str | Path | None = None,
    design_path: str | Path | None = None,
    draft_path: str | Path | None = None,
    branch: str | None = None,
    description: str | None = None,
    workdir: Path,
    run_id: str,
    multi_model: bool = True,
) -> str:
    """Derive a concise semantic tab title from explicit input or kind-specific fallbacks."""
    spec = spec_for(run_kind)
    max_len = title_max_len(spec.kind, multi_model)
    workdir_name = Path(workdir).name
    if spec.kind == "delegate":
        candidates: list[str | None] = [
            explicit_title,
            _stem_title(plan_path),
            _stem_title(design_path),
            _branch_title(branch),
            workdir_name,
        ]
    elif spec.kind == "design-review":
        candidates = [
            explicit_title,
            _stem_title(design_path),
            _stem_title(plan_path),
            _stem_title(draft_path),
            _branch_title(branch),
            workdir_name,
        ]
    else:
        candidates = [
            explicit_title,
            _branch_title(branch),
            _stem_title(file_backed_plan_path(plan_path, workdir)),
            _description_title(description),
            workdir_name,
        ]
    for raw in candidates:
        cleaned = sanitize_tab_title(raw, max_len=max_len)
        if cleaned:
            return cleaned
    return sanitize_tab_title(run_id, max_len=max_len) or run_id[:max_len]


def format_tab_label(
    run_kind: str,
    tab_title: str | None,
    *,
    run_id: str,
    tab_prefix: str,
    role: str,
    profile: str | None = None,
    multi_model: bool = True,
) -> str:
    """Format the base tab label (without status suffix) for new semantic runs or legacy runs."""
    if role == "orchestrator":
        who = "orch"
    elif role == "fixer":
        who = "fixer"
    else:
        who = profile or role
    clean_title = tab_title.strip() if isinstance(tab_title, str) else ""
    if not clean_title:
        return f"{tab_prefix}-{run_id}: {who}"
    if run_kind == "delegate":
        return f"{tab_prefix}: {clean_title}"
    if run_kind == "design-review" and not multi_model:
        return f"{tab_prefix}: {clean_title}"
    return f"{tab_prefix} {clean_title}: {who}"


def _planned_labels_from_run(run_data: Mapping) -> list[str]:
    raw_title = run_data.get("tab_title")
    tab_title = raw_title.strip() if isinstance(raw_title, str) else ""
    if not tab_title:
        return []
    try:
        spec = spec_for(run_data)
    except SessionError:
        return []
    run_id = run_data.get("run_id") if isinstance(run_data.get("run_id"), str) else ""
    out: list[str] = []
    if spec.kind == "delegate":
        out.append(format_tab_label(
            "delegate", tab_title, run_id=run_id, tab_prefix=spec.tab_prefix, role="delegate", multi_model=False,
        ))
    elif spec.kind == "design-review":
        reviewers = run_data.get("reviewers")
        if isinstance(reviewers, list) and reviewers:
            multi = len(reviewers) > 1
            for rv in reviewers:
                prof = rv.get("profile") if isinstance(rv, Mapping) else None
                out.append(format_tab_label(
                    "design-review", tab_title, run_id=run_id, tab_prefix=spec.tab_prefix,
                    role="reviewer", profile=prof if isinstance(prof, str) else None, multi_model=multi,
                ))
        else:
            out.append(format_tab_label(
                "design-review", tab_title, run_id=run_id, tab_prefix=spec.tab_prefix, role="reviewer", multi_model=False,
            ))
    elif spec.kind == "review":
        out.append(format_tab_label("review", tab_title, run_id=run_id, tab_prefix=spec.tab_prefix, role="orchestrator"))
        out.append(format_tab_label("review", tab_title, run_id=run_id, tab_prefix=spec.tab_prefix, role="fixer"))
        reviewers = run_data.get("reviewers")
        if isinstance(reviewers, list):
            for rv in reviewers:
                prof = rv.get("profile") if isinstance(rv, Mapping) else None
                if isinstance(prof, str) and prof:
                    out.append(format_tab_label(
                        "review", tab_title, run_id=run_id, tab_prefix=spec.tab_prefix, role="reviewer", profile=prof,
                    ))
    return out


def run_dirs(runs_dir: Path) -> list[Path]:
    """Every run directory of every project under <runs_dir>, skipping symlinks and unreadable project dirs."""
    out: list[Path] = []
    for proj_dir in Path(runs_dir).iterdir():
        try:
            if proj_dir.is_symlink() or not proj_dir.is_dir():
                continue
            entries = list(proj_dir.iterdir())
        except OSError:
            continue
        for run_dir in entries:
            try:
                if run_dir.is_symlink() or not run_dir.is_dir():
                    continue
            except OSError:
                continue
            out.append(run_dir)
    return out


def terminal_owner(runs_dir: Path, terminal_id: str, *, but: Path) -> Path | None:
    """The run directory other than <but> whose status.json records <terminal_id>, or None."""
    excluded = Path(but).resolve()
    for run_dir in run_dirs(runs_dir):
        try:
            if run_dir.resolve() == excluded:
                continue
            data = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        orch = data.get("orchestrator")
        if isinstance(orch, Mapping) and orch.get("terminal_id") == terminal_id:
            return run_dir
        agents = data.get("agents")
        if isinstance(agents, Mapping):
            for agent in agents.values():
                if isinstance(agent, Mapping) and agent.get("terminal_id") == terminal_id:
                    return run_dir
    return None


def collect_active_tab_labels(herdr: Herdr, runs_dir: Path, environ: Mapping[str, str]) -> set[str]:
    """Collect normalized base tab labels from live herdr tabs and active runs that may still open tabs."""
    labels: set[str] = set()
    live_tab_ids: set[str] = set()
    r = herdr.tab_list()
    tabs = r.result.get("tabs") if (r.ok and isinstance(r.result, Mapping)) else None
    tab_list_ok = isinstance(tabs, list)
    if tab_list_ok:
        for tab in tabs:
            if isinstance(tab, Mapping):
                tid = tab.get("tab_id")
                if isinstance(tid, str) and tid:
                    live_tab_ids.add(tid)
                lbl = tab.get("label")
                if isinstance(lbl, str) and lbl:
                    labels.add(strip_tab_suffix(lbl))

    try:
        dirs = run_dirs(runs_dir)
    except OSError:
        return labels
    for run_dir in dirs:
        status_path = run_dir / "status.json"
        try:
            status_data = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(status_data, dict) or status_data.get("closed_at") is not None:
            continue
        run_data = _read_run_json(run_dir)
        if not matches_herdr_session(run_data, environ):
            continue
        # herdr listed its tabs, so a stored label adds nothing: its tab is in that list, was closed by hand, or
        # was renamed. Only a run that may still open tabs reserves its planned names. Without the list, every
        # unclosed run reserves its labels.
        if tab_list_ok:
            try:
                spec = spec_for(run_data)
            except SessionError:
                continue
            phase = status_data.get("phase")
            if phase in spec.closable_phases:
                continue
            if spec.kind == "delegate":
                if phase == "delegated":
                    continue
            elif spec.kind == "design-review":
                if phase != "starting":
                    continue
            elif spec.kind == "review":
                if phase != "starting":
                    orch = status_data.get("orchestrator")
                    orch_tab = orch.get("tab") if isinstance(orch, Mapping) else None
                    if isinstance(orch_tab, str) and orch_tab and orch_tab not in live_tab_ids:
                        continue
            for lbl in _planned_labels_from_run(run_data):
                labels.add(strip_tab_suffix(lbl))
            continue
        orch = status_data.get("orchestrator")
        if isinstance(orch, Mapping):
            lbl = orch.get("tab_label")
            if isinstance(lbl, str) and lbl:
                labels.add(strip_tab_suffix(lbl))
        agents = status_data.get("agents")
        if isinstance(agents, Mapping):
            for agent in agents.values():
                if isinstance(agent, Mapping):
                    lbl = agent.get("tab_label")
                    if isinstance(lbl, str) and lbl:
                        labels.add(strip_tab_suffix(lbl))
        for lbl in _planned_labels_from_run(run_data):
            labels.add(strip_tab_suffix(lbl))
    return labels


def disambiguate_tab_title(
    run_kind: str,
    tab_title: str,
    *,
    active_labels: set[str],
    workdir: Path,
    run_id: str,
    tab_prefix: str,
    roles_profiles: Sequence[tuple[str, str | None]],
    multi_model: bool = True,
) -> str:
    """Disambiguate <tab_title> when any proposed base label collides with <active_labels>."""
    active = {strip_tab_suffix(lbl) for lbl in active_labels if isinstance(lbl, str)}

    def collides(candidate: str) -> bool:
        return any(
            format_tab_label(
                run_kind,
                candidate,
                run_id=run_id,
                tab_prefix=tab_prefix,
                role=role,
                profile=profile,
                multi_model=multi_model,
            ) in active
            for role, profile in roles_profiles
        )

    if not collides(tab_title):
        return tab_title

    max_len = title_max_len(run_kind, multi_model)
    repo_full = sanitize_tab_title(Path(workdir).name, max_len=max_len)
    if repo_full and repo_full.lower() != tab_title.strip().lower():
        repo_max = max(1, max_len - 2)
        repo_budget = min(repo_max, max(max_len // 2, max_len - 1 - len(tab_title)))
        repo_short = repo_full if len(repo_full) <= repo_budget else sanitize_tab_title(Path(workdir).name, max_len=repo_budget)
        if repo_short and repo_short.lower() != tab_title.strip().lower():
            title_budget = max_len - 1 - len(repo_short)
            title_part = tab_title if len(tab_title) <= title_budget else sanitize_tab_title(tab_title, max_len=title_budget)
            if title_part and title_part.lower() != repo_short.lower():
                candidate = f"{title_part}/{repo_short}"
                if not collides(candidate):
                    return candidate

    n = 2
    while True:
        suffix = f" #{n}"
        title_budget = max_len - len(suffix)
        if title_budget > 0:
            base = (
                tab_title
                if len(tab_title) <= title_budget
                else (sanitize_tab_title(tab_title, max_len=title_budget) or tab_title[:title_budget].strip())
            )
            candidate = f"{base}{suffix}" if base else f"#{n}"[:max_len]
        else:
            candidate = f"#{n}"[:max_len]
        if not collides(candidate):
            return candidate
        n += 1


def check_herdr_env(herdr: Herdr, environ: Mapping[str, str], runner_path: Path) -> str:
    """Validate herdr environment, server liveness, and runner binary; return workspace_id."""
    if environ.get("HERDR_ENV") != "1":
        raise SessionError("not inside herdr: HERDR_ENV is not 1")
    workspace_id = environ.get("HERDR_WORKSPACE_ID")
    if not workspace_id:
        raise SessionError("HERDR_WORKSPACE_ID is not set; run from a herdr-managed pane")
    if not herdr.status_ok():
        raise SessionError("herdr server is not running (check `herdr status`)")
    if not Path(runner_path).is_file():
        raise SessionError(f"runner not found: {runner_path}")
    return workspace_id


def resolve_workspace(
    cwd: Path,
    *,
    require_git: bool,
    allow_unsafe_root: bool = False,
    environ: Mapping[str, str] = os.environ,
) -> tuple[Path, bool]:
    """Resolve the workspace root and whether it is a git repository.

    Real git errors (e.g. dubious ownership, timeout) always raise SessionError even when require_git=False.
    Outside git, unsafe directories (/, $HOME and its ancestors, and any top-level directory such as
    /tmp, /var, /etc, /usr) are refused unless allow_unsafe_root=True so startup trust dialogs can never
    permanently trust them.
    """
    try:
        repo = gitutil.try_repo_root(cwd)
    except gitutil.GitError as e:
        raise SessionError(str(e)) from e
    if repo is not None:
        return repo, True
    if require_git:
        raise SessionError(f"not inside a git repository: {cwd}")
    workdir = Path(cwd).resolve()
    if not allow_unsafe_root:
        home = Path(environ.get("HOME") or Path.home()).resolve()
        unsafe = {
            Path("/").resolve(),
            home,
            Path("/tmp").resolve(),
            Path("/var").resolve(),
            Path("/etc").resolve(),
            Path("/usr").resolve(),
        }
        if workdir in unsafe or home.is_relative_to(workdir) or len(workdir.parts) <= 2:
            raise SessionError(
                f"refusing to run outside git in {workdir}: startup trust dialogs would permanently trust this "
                f"directory; run from a project directory instead"
            )
    return workdir, False


def new_run_id(prefix: str = "hr", rng: random.Random | None = None) -> str:
    rng = rng or random.SystemRandom()
    return prefix + "".join(rng.choice(RUN_ID_ALPHABET) for _ in range(4))


def basename_slug(root: Path) -> str:
    """The readable half of a project directory name."""
    return re.sub(r"[^a-z0-9_-]", "-", Path(root).name.lower()) or "repo"


def project_slug(root: Path) -> str:
    """Readable, but unique per workspace path: two checkouts named `app` must not share a run
    directory or a `latest` symlink."""
    digest = hashlib.sha256(str(Path(root).resolve()).encode("utf-8")).hexdigest()[:6]
    return f"{basename_slug(root)}-{digest}"


def resolve_input_file(raw: str, label: str, cwd: Path) -> tuple[Path, Path]:
    """Resolve an input file path relative to <cwd> after expanduser() and verify it is a regular file."""
    text = raw.strip()
    if not text:
        raise SessionError(f"{label} path cannot be empty")
    try:
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            candidate = Path(cwd) / candidate
        resolved = candidate.resolve()
        is_file = resolved.is_file()
    except (OSError, RuntimeError) as e:
        raise SessionError(f"cannot access {label} file {raw}: {e}") from e
    if not is_file:
        raise SessionError(f"{label} file not found or not a regular file: {raw}")
    return candidate, resolved


def doc_reference(entry: Mapping[str, str | None]) -> str:
    if entry.get("staged"):
        if entry.get("original"):
            return f"{entry['staged']} (staged copy of {entry['original']})"
        return str(entry["staged"])
    return str(entry["original"])


def reviewers_table(reviewers: list[dict], run_dir: Path) -> str:
    return "\n".join(
        f"  - `{rv['name']}` — profile `{rv['profile']}` ({rv['kind']}); prompt `{run_dir}/prompts/{rv['profile']}.md`; "
        f"result `{run_dir}/reviews/{rv['profile']}.md`; scratch `{run_dir}/scratch/{rv['profile']}/`"
        for rv in reviewers
    )


def copy_private_file(src: Path, dest: Path) -> None:
    """Copy <src> to <dest> with mode 0o600 without following a symlink at <dest>."""
    src = Path(src)
    dest = Path(dest)
    if dest.exists() and os.path.samefile(src, dest):
        if not dest.is_symlink():
            os.chmod(dest, 0o600)
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    with open(src, "rb") as fin:
        fd = -1
        tmp: Path | None = None
        for _ in range(16):
            candidate = dest.parent / f".{dest.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
            try:
                fd = os.open(candidate, flags, 0o600)
                tmp = candidate
                break
            except FileExistsError:
                continue
        if tmp is None:
            raise FileExistsError(f"cannot create temporary file in {dest.parent}")
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "wb") as fout:
                fd = -1
                shutil.copyfileobj(fin, fout)
            os.replace(tmp, dest)
            tmp = None
        finally:
            if fd >= 0:
                os.close(fd)
            if tmp is not None:
                tmp.unlink(missing_ok=True)


def stage_doc(path: Path, role_name: str, workdir: Path, run_dir: Path) -> tuple[Path, bool]:
    """Return (resolved_path, False) for files inside workdir, or copy external files into
    <run_dir>/docs/<role_name><suffix> (mode 0o600) and return (copy_path, True)."""
    if not role_name or "/" in role_name or "\\" in role_name or role_name in (".", ".."):
        raise SessionError(f"invalid staging role name: {role_name!r}")
    try:
        source = Path(path).expanduser().resolve()
        is_file = source.is_file()
    except (OSError, RuntimeError) as e:
        raise SessionError(f"cannot access {role_name} file {path}: {e}") from e
    if not is_file:
        raise SessionError(f"{role_name} file not found: {path}")
    root = Path(workdir).resolve()
    if source.is_relative_to(root):
        return source, False
    suffix = Path(path).suffix or source.suffix or ".md"
    docs_dir = Path(run_dir) / "docs"
    copy_path = docs_dir / f"{role_name}{suffix}"
    try:
        docs_dir.mkdir(parents=True, exist_ok=True)
        copy_private_file(source, copy_path)
    except OSError as e:
        raise SessionError(f"cannot stage {role_name} file {path}: {e}") from e
    return copy_path, True


def stage_text(text: str, run_dir: Path, rel_path: str) -> Path:
    """Write UTF-8 text into <run_dir>/<rel_path> with mode 0o600."""
    run_root = Path(run_dir).resolve()
    rel = Path(rel_path)
    if rel.is_absolute():
        raise SessionError(f"staging path must be relative to run_dir: {rel_path!r}")
    dest = Path(run_dir) / rel
    resolved = dest.resolve()
    if resolved == run_root or not resolved.is_relative_to(run_root):
        raise SessionError(f"staging path escapes run_dir: {rel_path!r}")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError as e:
        raise SessionError(f"cannot write {dest}: {e}") from e
    return dest


def _read_run_json(run_dir: Path) -> dict:
    try:
        data = json.loads((Path(run_dir) / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _run_kind_of_dir(run_dir: Path) -> RunKindSpec:
    raw = _read_run_json(run_dir).get("run_kind")
    return RUN_KINDS[raw] if isinstance(raw, str) and raw in RUN_KINDS else RUN_KINDS["review"]


def unfinished_run_entries(project_dir: Path) -> list[tuple[str, str, str]]:
    """Return (run_kind, dir_name, phase) for every non-closable run under <project_dir>."""
    found: list[tuple[str, str, str]] = []
    if not Path(project_dir).is_dir():
        return found
    for d in sorted(Path(project_dir).iterdir()):
        st = d / "status.json"
        if d.is_symlink() or not st.exists():
            continue
        try:
            data = json.loads(st.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        phase = data.get("phase")
        spec = _run_kind_of_dir(d)
        if phase not in spec.closable_phases:
            found.append((spec.kind, d.name, str(phase)))
    return found


def unfinished_runs(project_dir: Path) -> list[str]:
    """Warning lines worded per run kind for every unfinished run under <project_dir>."""
    out: list[str] = []
    base = Path(project_dir)
    for kind, name, phase in unfinished_run_entries(base):
        raw_title = _read_run_json(base / name).get("tab_title")
        title_part = f" [{raw_title.strip()}]" if isinstance(raw_title, str) and raw_title.strip() else ""
        out.append(f"{_UNFINISHED_PREFIX[kind]}: {name}{title_part} ({phase})")
    return out


def collect_secrets(cfg: Config, environ: Mapping[str, str]) -> list[str]:
    """Collect profile env values and raw ${VAR} values that must be masked in runner.log."""
    secrets = [v for p in cfg.profiles.values() for k, v in p.env.items() if is_secretish(k, v)]
    for name in cfg.env_var_refs:
        raw = environ.get(name)
        if raw and is_secretish(name, raw):     # the same secrets before ${VAR} expansion
            secrets.append(raw)
    return secrets


def make_logger(log_path: Path, prefix: str) -> Callable[[str], None]:
    path = Path(log_path)

    def log(line: str) -> None:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {prefix}: {line}\n")

    return log


def profile_spec(cfg: Config, profile: str, name: str, runs_dir: Path, agent_dir: Path) -> dict:
    p = cfg.profiles[profile]
    return {
        "name": name,
        "profile": profile,
        "kind": p.kind,
        "args": startup_args(p.kind, p.args, runs_dir, agent_dir),
        "env_keys": sorted(p.env),
    }


def validate_agy_profiles(cfg: Config, profiles: Iterable[str], workdir: Path, home: Path) -> None:
    """Validate every selected agy profile's --settings before creating the run directory."""
    for pname in dict.fromkeys(profiles):
        if cfg.profiles[pname].kind == "agy":
            # Its own --settings is merged into the session settings of its agents: check it before anything is made.
            try:
                agy.load_settings(agy.split_settings(cfg.profiles[pname].args)[0], workdir, home)
            except agy.AgyError as e:
                raise SessionError(f"profile '{pname}': {e}") from e


def write_opencode_config(run_dir: Path, specs: Iterable[dict], *, interactive: bool = False) -> None:
    """Write <run_dir>/opencode.json when any spec is an opencode agent."""
    if any(spec["kind"] == "opencode" for spec in specs):
        # Every opencode agent of the run reads it through OPENCODE_CONFIG (kinds.startup_env).
        (Path(run_dir) / OPENCODE_CONFIG_NAME).write_text(
            json.dumps(opencode_config(run_dir, interactive=interactive), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )


def atomic_symlink(link_path: Path, target: str) -> None:
    """Create or replace a symlink atomically via a PID-scoped temporary link and os.replace."""
    link = Path(link_path)
    tmp = link.with_name(f"{link.name}.{os.getpid()}.tmp")
    try:
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(target)
        os.replace(tmp, link)
    finally:
        tmp.unlink(missing_ok=True)


def update_latest_link(project_dir: Path, run_dir: Path, run_kind: str) -> str | None:
    """Atomically update the per-kind latest symlink; return warning text on OSError, else None."""
    spec = spec_for(run_kind)
    latest = Path(project_dir) / spec.latest_name
    try:
        atomic_symlink(latest, Path(run_dir).name)
    except OSError as e:
        return f"cannot update {latest}: {e}"
    return None


def _refuse_into_dialog(
    spec: dict,
    role_label: str,
    tab_id: str,
    run_dir: Path,
    retry: bool = False,
    *,
    after_retry: bool = False,
    state: dict | None = None,
) -> None:
    """herdr does not recognise agy's file dialog and would type the prompt into it: the sensor's state tells.
    Before the <retry> of a stalled prompt, the first one reached agy, which may be at work on it."""
    if spec["kind"] != "agy":
        return
    current = agy.read_state(run_dir, spec["name"]) if state is None else state
    if not agy.confirms(current):
        return
    if after_retry:
        what = (f"the retry prompt stalled and agy now waits for a confirmation in tab {tab_id}. "
                f"Check the tab, close it with `herdr-review close {run_dir}`, then launch again.")
    elif retry:
        what = (f"the first prompt stalled and agy now waits for a confirmation in tab {tab_id}; no second prompt was "
                f"sent. Check the tab, close it with `herdr-review close {run_dir}`, then launch again.")
    else:
        what = (f"it waits for a confirmation in tab {tab_id}; no prompt was sent. Check the tab, close it with "
                f"`herdr-review close {run_dir}`, then launch again.")
    raise SessionError(f"{role_label} '{spec['profile']}': {what}\nRun directory: {run_dir}")


def _agy_agent_alive(herdr: Herdr, name: str) -> bool:
    """Whether herdr still tracks <name>: only an explicit agent_not_found counts as exited."""
    res = herdr.agent_get(name)
    return not (not res.ok and res.error_code == "agent_not_found")


def _prompt_once_single_tab(
    *,
    herdr: Herdr,
    run_dir: Path,
    spec: dict,
    tab_id: str,
    prompt_text: str,
    role_label: str,
    log: Callable[[str], None],
    timeout_ms: int,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    agy_poll_sec: float | None,
    is_retry: bool = False,
    orig_before_state: dict | None = None,
    orig_prior_error: bool = False,
    orig_prior_active: bool = False,
    orig_had_sensor: bool = False,
    stalled_result: HerdrResult | None = None,
) -> tuple[HerdrResult, dict | None, dict | None, bool, bool, bool]:
    before_state = agy.read_state(run_dir, spec["name"]) if spec["kind"] == "agy" else None
    if spec["kind"] == "agy":
        if is_retry:
            if agy.confirms(before_state):
                _refuse_into_dialog(spec, role_label, tab_id, run_dir, retry=True, state=before_state)
            st = agy.prompt_status(
                before_state,
                before_state=orig_before_state,
                allow_active_state=not orig_prior_active,
            )
            if st == "working":
                log(f"{spec['name']}: agy sensor reports new work before retry; not sending a second prompt")
                return HerdrResult(True, 0), before_state, None, False, orig_had_sensor, False
            if st == "confirm":
                _refuse_into_dialog(spec, role_label, tab_id, run_dir, retry=True, state=before_state)
            if st == "error" and not orig_prior_error:
                log(f"{spec['name']}: agy entered error state before retry; not sending a second prompt")
                return (
                    HerdrResult(False, 1, error_code="agy_error", message="agy entered error state after prompt"),
                    before_state,
                    None,
                    False,
                    orig_had_sensor,
                    False,
                )
            if st == "missing" and (orig_before_state is not None or orig_had_sensor):
                log(f"{spec['name']}: agy state file disappeared before retry; not sending a second prompt")
                return (
                    stalled_result
                    or HerdrResult(
                        False,
                        1,
                        error_code="agent_prompt_stalled",
                        message="agy state file disappeared before retry",
                    ),
                    before_state,
                    None,
                    False,
                    orig_had_sensor,
                    False,
                )
        elif agy.confirms(before_state):
            _refuse_into_dialog(spec, role_label, tab_id, run_dir, retry=is_retry, state=before_state)
    if is_retry:
        log(f"{role_label} prompt stalled, retrying once")
    confirm_state: dict | None = None
    prior_error = isinstance(before_state, dict) and before_state.get("agent_state") == "error"
    had_sensor = before_state is not None
    r = herdr.agent_prompt(spec["name"], prompt_text, until="working", timeout_ms=timeout_ms)
    prior_active = (not r.ok) and agy._is_active_work_state(before_state)
    if spec["kind"] == "agy" and (r.ok or r.error_code in ("agent_prompt_stalled", "timeout")):
        if before_state is not None or agy.read_state(run_dir, spec["name"]) is not None:
            had_sensor = True
            check = agy.confirm_prompt(
                run_dir,
                spec["name"],
                herdr_ok=r.ok,
                before_state=before_state,
                timeout_sec=0.0 if r.error_code == "timeout" else None,
                poll_sec=agy.PROMPT_POLL_SEC if agy_poll_sec is None else agy_poll_sec,
                clock=clock,
                sleep=sleep,
            )
            if (
                prior_error
                and isinstance(check.state, dict)
                and not agy._same_snapshot(check.state, before_state)
                and check.state.get("agent_state") != "error"
            ):
                prior_error = False
            if (
                prior_active
                and isinstance(check.state, dict)
                and not agy._same_snapshot(check.state, before_state)
                and not agy._is_active_work_state(check.state)
            ):
                prior_active = False
            if r.ok:
                if check.outcome == "fallback":
                    log(
                        f"{spec['name']}: agy state file disappeared during prompt confirmation; "
                        f"going by herdr's status alone"
                    )
                elif check.outcome == "confirm":
                    log(f"{spec['name']}: {role_label} prompt accepted; agy waits for a confirmation in tab {tab_id}")
                elif check.outcome == "error":
                    log(f"{spec['name']}: agy entered error state after prompt")
                    r = HerdrResult(False, 1, error_code="agy_error", message="agy entered error state after prompt")
                elif check.outcome == "stalled":
                    log(f"{spec['name']}: herdr reported working, but agy sensor stayed idle")
                    r = HerdrResult(
                        False,
                        1,
                        error_code="agent_prompt_stalled",
                        message="herdr reported working, but agy sensor stayed idle",
                    )
            else:
                if check.outcome == "working":
                    log(f"{spec['name']}: herdr reported {r.error_code}, but agy sensor reports new work; not retrying")
                    r = HerdrResult(True, 0)
                elif check.outcome == "confirm":
                    confirm_state = check.state
                elif check.outcome == "error":
                    log(f"{spec['name']}: agy entered error state after prompt")
                    r = HerdrResult(False, 1, error_code="agy_error", message="agy entered error state after prompt")
    return r, before_state, confirm_state, prior_error, had_sensor, prior_active


def start_single_tab_agent(
    *,
    herdr: Herdr,
    status: RunStatus,
    run_dir: Path,
    workspace_id: str,
    workdir: Path,
    spec: dict,
    tab_label: str,
    env: dict[str, str],
    prompt_text: str,
    role_label: str,
    log: Callable[[str], None],
    on_tab_created: Callable[[str, str, str | None], None] | None = None,
    timeout_ms: int = 60000,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    agy_poll_sec: float | None = None,
) -> tuple[str, str]:
    """Create one tab, start its agent with startup-dialog/Codex-update/agy guards, and send the initial prompt.

    On any SessionError, marks status.json 'aborted' with abort_reason, leaves the tab open for inspection,
    and re-raises SessionError.
    """
    profile = spec["profile"]
    try:
        r = herdr.tab_create(workspace_id, str(workdir), tab_label, env, focus=False)
        if not r.ok or not r.result:
            raise SessionError(f"herdr tab create failed: {r.error_code}: {r.message}\nRun directory: {run_dir}")
        try:
            tab_id = r.result["tab"]["tab_id"]
            pane_id = r.result["root_pane"]["pane_id"]
        except (KeyError, TypeError) as e:
            raise SessionError(f"unexpected `tab create` response: {r.text[:300]}\nRun directory: {run_dir}") from e
        terminal_id = response_id(r.result, "root_pane", "terminal_id")
        if on_tab_created is not None:
            on_tab_created(tab_id, pane_id, terminal_id)

        r = herdr.agent_start(spec["name"], spec["kind"], pane_id, spec["args"])
        refusal = None
        outcome = None
        if r.ok:
            if spec["kind"] == "agy":
                ready = agy.wait_for_state(
                    run_dir,
                    spec["name"],
                    check_alive=lambda: _agy_agent_alive(herdr, spec["name"]),
                    poll_sec=agy.READY_POLL_SEC if agy_poll_sec is None else agy_poll_sec,
                    clock=clock,
                    sleep=sleep,
                )
                if ready.status == "exited":
                    screen = herdr.mask(herdr.pane_read(pane_id) or "")
                    raise SessionError(
                        f"{role_label} '{profile}' failed to start: agent exited before its interface was ready\n"
                        f"Tab {tab_id} is left open for inspection. Last screen:\n{screen[-2000:]}\n"
                        f"Run directory: {run_dir}"
                    )
                if ready.status == "timeout":
                    log(
                        f"{spec['name']}: no agy state file within {int(agy.READY_TIMEOUT_SEC)}s; "
                        f"going by herdr's status alone"
                    )
                elif ready.status == "ready" and ready.state is not None and not agy.is_settled_ready(ready.state):
                    log(
                        f"{spec['name']}: agy state did not settle within {int(agy.READY_SETTLE_SEC)}s "
                        f"(agent_state={ready.state.get('agent_state')!r}, "
                        f"context_window={ready.state.get('context_window')!r}); proceeding"
                    )
            # herdr 0.9.0 takes Claude Code's MCP dialog with several servers for an idle agent:
            # look before the prompt is typed into it. A screen herdr could not read stops the launch too.
            outcome = mcp_check(herdr, spec["name"], kind=spec["kind"])
            if not outcome.resolved:
                refusal = outcome.refusal or MCP_UNCHECKED
        elif r.error_code == "agent_not_ready":
            outcome = resolve_startup_dialog(herdr, spec["name"], kind=spec["kind"])
            if outcome.resolved:
                log(f"{role_label} startup dialog resolved automatically")
                r = HerdrResult(True, 0)
            refusal = outcome.refusal
        if refusal:
            raise SessionError(
                f"{role_label} '{profile}' failed to start: {refusal}\n"
                f"Tab {tab_id} is left open for inspection.\n"
                f"Run directory: {run_dir}"
            )
        if outcome is not None and spec["kind"] == "codex" and (outcome.codex_update or outcome.codex_updating):
            what = "is running or finished a startup update" if outcome.codex_updating else "shows a startup update screen"
            raise SessionError(
                f"{role_label} '{profile}' failed to start: Codex {what} in tab {tab_id}; "
                f"finish or wait for the update, close with `herdr-review close {run_dir}`, and launch again.\n"
                f"Tab {tab_id} is left open for inspection.\n"
                f"Run directory: {run_dir}"
            )
        if not r.ok:
            screen = herdr.mask(herdr.pane_read(pane_id) or "")
            raise SessionError(
                f"{role_label} '{profile}' failed to start: {r.error_code}: {r.message}\n"
                f"Tab {tab_id} is left open for inspection. Last screen:\n{screen[-2000:]}\n"
                f"Run directory: {run_dir}"
            )

        before_screen = outcome.screen if outcome is not None else None
        _refuse_into_dialog(spec, role_label, tab_id, run_dir)
        r, before_state, confirm_state, prior_error, had_sensor, prior_active = _prompt_once_single_tab(
            herdr=herdr,
            run_dir=run_dir,
            spec=spec,
            tab_id=tab_id,
            prompt_text=prompt_text,
            role_label=role_label,
            log=log,
            timeout_ms=timeout_ms,
            clock=clock,
            sleep=sleep,
            agy_poll_sec=agy_poll_sec,
        )
        if not r.ok and r.error_code in ("agent_prompt_stalled", "timeout"):
            log(f"{role_label} prompt stalled; checking screen before retry")
            _refuse_into_dialog(spec, role_label, tab_id, run_dir, retry=True, state=confirm_state)
            retry_needed = True

            def recheck_agy_before_retry() -> bool:
                nonlocal r, prior_error, prior_active
                if spec["kind"] != "agy":
                    return False
                state = agy.read_state(run_dir, spec["name"])
                if (
                    prior_error
                    and isinstance(state, dict)
                    and not agy._same_snapshot(state, before_state)
                    and state.get("agent_state") != "error"
                ):
                    prior_error = False
                if (
                    prior_active
                    and isinstance(state, dict)
                    and not agy._same_snapshot(state, before_state)
                    and not agy._is_active_work_state(state)
                ):
                    prior_active = False
                if agy.confirms(state):
                    _refuse_into_dialog(spec, role_label, tab_id, run_dir, retry=True, state=state)
                st = agy.prompt_status(
                    state,
                    before_state=before_state,
                    allow_active_state=not prior_active,
                )
                if st == "working":
                    log(f"{spec['name']}: agy sensor reports new work before retry; not sending a second prompt")
                    r = HerdrResult(True, 0)
                    return True
                if st == "confirm":
                    _refuse_into_dialog(spec, role_label, tab_id, run_dir, retry=True, state=state)
                if st == "error" and not prior_error:
                    log(f"{spec['name']}: agy entered error state before retry; not sending a second prompt")
                    r = HerdrResult(False, 1, error_code="agy_error", message="agy entered error state after prompt")
                    return True
                if st == "missing" and (before_state is not None or had_sensor):
                    log(f"{spec['name']}: agy state file disappeared before retry; not sending a second prompt")
                    return True
                return False

            if recheck_agy_before_retry():
                retry_needed = False
            elif spec["kind"] == "agy" and agy._is_active_work_state(before_state):
                log(f"{spec['name']}: agy sensor was already active before stalled prompt; not retrying")
                retry_needed = False
            else:
                again = mcp_check(herdr, spec["name"], kind=spec["kind"])
                if recheck_agy_before_retry():
                    retry_needed = False
                else:
                    if again.refusal:
                        raise SessionError(
                            f"{role_label} '{profile}': the first prompt stalled and the screen now shows a dialog the "
                            f"runner never answers: {again.refusal}; no second prompt was sent.\n"
                            f"Tab {tab_id} is left open for inspection.\n"
                            f"Run directory: {run_dir}"
                        )
                    if not again.resolved:
                        raise SessionError(
                            f"{role_label} '{profile}': the first prompt stalled and the screen could not be read to check "
                            f"for a dialog; no second prompt was sent.\n"
                            f"Tab {tab_id} is left open for inspection.\n"
                            f"Run directory: {run_dir}"
                        )
                    if spec["kind"] == "codex" and (again.codex_update or again.codex_updating):
                        what = (
                            "Codex is running or finished a startup update"
                            if again.codex_updating
                            else "Codex shows a startup update screen"
                        )
                        raise SessionError(
                            f"{role_label} '{profile}': the first prompt stalled and {what}; "
                            f"finish or wait for the update, close with `herdr-review close {run_dir}`, and launch again; "
                            f"no second prompt was sent.\n"
                            f"Tab {tab_id} is left open for inspection.\n"
                            f"Run directory: {run_dir}"
                        )
                    if (before_screen is not None and again.screen is not None
                            and screen_changed_materially(before_screen, again.screen)):
                        raise SessionError(
                            f"{role_label} '{profile}': the first prompt stalled and the screen changed unexpectedly "
                            f"(the agent may already be working on the prompt, or an unknown dialog or menu may be open); "
                            f"no second prompt was sent.\n"
                            f"Tab {tab_id} is left open for inspection — check it before relaunching.\n"
                            f"Run directory: {run_dir}"
                        )
            if retry_needed:
                r, _, retry_confirm_state, _, _, _ = _prompt_once_single_tab(
                    herdr=herdr,
                    run_dir=run_dir,
                    spec=spec,
                    tab_id=tab_id,
                    prompt_text=prompt_text,
                    role_label=role_label,
                    log=log,
                    timeout_ms=timeout_ms,
                    clock=clock,
                    sleep=sleep,
                    agy_poll_sec=agy_poll_sec,
                    is_retry=True,
                    orig_before_state=before_state,
                    orig_prior_error=prior_error,
                    orig_prior_active=prior_active,
                    orig_had_sensor=had_sensor,
                    stalled_result=r,
                )
                if not r.ok and spec["kind"] == "agy" and (
                    retry_confirm_state is not None or r.error_code in ("agent_prompt_stalled", "timeout")
                ):
                    _refuse_into_dialog(
                        spec,
                        role_label,
                        tab_id,
                        run_dir,
                        after_retry=True,
                        state=retry_confirm_state,
                    )
        if not r.ok and spec["kind"] == "agy":
            # agy may be at work on the prompt, or wait on a dialog herdr does not see, which a prompt sent by command
            # could approve: the message prints no such command.
            raise SessionError(
                f"{role_label} did not start working: {r.error_code}: {r.message}\n"
                f"agy may already be working on the prompt, or wait for a confirmation that herdr does not see, in tab "
                f"{tab_id}: check the tab and answer any dialog there yourself. Only if agy sits idle with no dialog, "
                f"type this prompt into it by hand:\n  {prompt_text}\n"
                f"A prompt sent by command could approve a dialog. Or close the run with "
                f"`herdr-review close {run_dir}` and launch again.\n"
                f"Run directory: {run_dir}"
            )
        if not r.ok:
            raise SessionError(
                f"{role_label} did not start working: {r.error_code}: {r.message}\n"
                f"Re-prompt by hand:\n  herdr agent prompt {spec['name']} \"{prompt_text}\"\n"
                f"Run directory: {run_dir}"
            )
    except SessionError as e:
        # The directory stays for inspection, but the run must not be reported as unfinished forever.
        status.transition_phase(("starting",), "aborted", fields={"abort_reason": str(e)})
        raise
    return tab_id, pane_id
