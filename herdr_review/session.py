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
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping

from . import agy, gitutil
from .config import Config, is_secretish
from .dialogs import MCP_UNCHECKED, mcp_check, resolve_startup_dialog, screen_changed_materially
from .herdr import Herdr, HerdrResult
from .kinds import OPENCODE_CONFIG_NAME, opencode_config, startup_args
from .status import RunStatus

RUN_ID_ALPHABET = string.ascii_lowercase + string.digits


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


def _run_kind_of_dir(run_dir: Path) -> RunKindSpec:
    run_file = run_dir / "run.json"
    try:
        data = json.loads(run_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return RUN_KINDS["review"]
    if not isinstance(data, dict):
        return RUN_KINDS["review"]
    raw = data.get("run_kind")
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
        except (OSError, json.JSONDecodeError):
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
    return [
        f"{_UNFINISHED_PREFIX[kind]}: {name} ({phase})"
        for kind, name, phase in unfinished_run_entries(project_dir)
    ]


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


def _refuse_into_dialog(spec: dict, role_label: str, tab_id: str, run_dir: Path, retry: bool = False) -> None:
    """herdr does not recognise agy's file dialog and would type the prompt into it: the sensor's state tells.
    Before the <retry> of a stalled prompt, the first one reached agy, which may be at work on it."""
    if spec["kind"] != "agy" or not agy.confirms(agy.read_state(run_dir, spec["name"])):
        return
    if retry:
        what = (f"the first prompt stalled and agy now waits for a confirmation in tab {tab_id}; no second prompt was "
                f"sent. Check the tab, close it with `herdr-review close {run_dir}`, then launch again.")
    else:
        what = (f"it waits for a confirmation in tab {tab_id}; no prompt was sent. Check the tab, close it with "
                f"`herdr-review close {run_dir}`, then launch again.")
    raise SessionError(f"{role_label} '{spec['profile']}': {what}\nRun directory: {run_dir}")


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
    status_record_cb: Callable[[str, str], None],
    timeout_ms: int = 60000,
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
        status_record_cb(tab_id, pane_id)

        r = herdr.agent_start(spec["name"], spec["kind"], pane_id, spec["args"])
        refusal = None
        outcome = None
        if r.ok:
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
            screen = herdr.pane_read(pane_id) or ""
            raise SessionError(
                f"{role_label} '{profile}' failed to start: {r.error_code}: {r.message}\n"
                f"Tab {tab_id} is left open for inspection. Last screen:\n{screen[-2000:]}\n"
                f"Run directory: {run_dir}"
            )

        before_screen = outcome.screen if outcome is not None else None
        _refuse_into_dialog(spec, role_label, tab_id, run_dir)
        r = herdr.agent_prompt(spec["name"], prompt_text, until="working", timeout_ms=timeout_ms)
        if not r.ok and r.error_code in ("agent_prompt_stalled", "timeout"):
            log(f"{role_label} prompt stalled; checking screen before retry")
            _refuse_into_dialog(spec, role_label, tab_id, run_dir, retry=True)
            again = mcp_check(herdr, spec["name"], kind=spec["kind"])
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
            log(f"{role_label} prompt stalled, retrying once")
            r = herdr.agent_prompt(spec["name"], prompt_text, until="working", timeout_ms=timeout_ms)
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
