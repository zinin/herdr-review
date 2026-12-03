"""Design & plan review workflow: preparation (`prepare_design_review`) and `DesignReviewWorkflow(AgentPool)`."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from . import PROMPTS_DIR, __version__, agy, gitutil
from .config import Config
from .herdr import Herdr
from .kinds import left_out_add_dirs
from .pool import AgentPool, RunnerError
from .render import render_file
from .scope import design_workspace_rules, exclusive_rules, kind_rules, supervision_rules
from .session import (
    SessionError,
    check_herdr_env,
    make_logger,
    new_run_id,
    profile_spec,
    project_slug,
    resolve_workspace,
    spec_for,
    stage_doc,
    unfinished_runs,
    update_latest_link,
    validate_agy_profiles,
    write_opencode_config,
)
from .status import RunStatus, StatusError


class DesignReviewError(Exception):
    pass


@dataclass
class DesignReviewOptions:
    preset: str | None = None
    reviewers: list[str] | None = None
    design: str | None = None
    plan: str | None = None
    draft_file: str | None = None
    context_file: str | None = None
    notes: str | None = None
    notes_file: str | None = None
    autodecide: bool | None = None


def _resolve_reviewers(cfg: Config, opts: DesignReviewOptions) -> list[str]:
    preset = None
    if opts.preset:
        preset = cfg.presets.get(opts.preset)
        if preset is None:
            raise DesignReviewError(
                f"preset '{opts.preset}' not found in config (have: {', '.join(cfg.presets) or 'none'})"
            )
    elif "default" in cfg.presets:
        preset = cfg.presets["default"]
    reviewers = list(opts.reviewers) if opts.reviewers is not None else (list(preset.reviewers) if preset else [])
    if not reviewers:
        raise DesignReviewError("no reviewers selected: pass --reviewers or define presets.default")
    if len(set(reviewers)) != len(reviewers):
        raise DesignReviewError("duplicate reviewer profiles: " + ", ".join(reviewers))
    for name in reviewers:
        if name not in cfg.profiles:
            raise DesignReviewError(f"unknown profile '{name}' (have: {', '.join(cfg.profiles)})")
    return reviewers


def _resolve_input_file(raw: str, label: str, cwd: Path) -> tuple[Path, Path]:
    """Resolve an input file path relative to <cwd> after expanduser() and verify it is a regular file."""
    text = raw.strip()
    if not text:
        raise DesignReviewError(f"{label} path cannot be empty")
    try:
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            candidate = Path(cwd) / candidate
        resolved = candidate.resolve()
        is_file = resolved.is_file()
    except (OSError, RuntimeError) as e:
        raise DesignReviewError(f"cannot access {label} file {raw}: {e}") from e
    if not is_file:
        raise DesignReviewError(f"{label} file not found or not a regular file: {raw}")
    return candidate, resolved


def _doc_reference(entry: Mapping[str, str | None]) -> str:
    if entry.get("staged"):
        return f"{entry['staged']} (staged copy of {entry['original']})"
    return str(entry["original"])


def _docs_block(docs: Mapping[str, Mapping[str, str | None]]) -> str:
    lines: list[str] = []
    for role in ("design", "plan", "draft", "context", "notes"):
        entry = docs.get(role)
        if not entry:
            continue
        original = entry["original"]
        staged = entry.get("staged")
        if role in ("design", "plan"):
            if staged:
                lines.append(
                    f"  - {role}: `{original}` (original — apply edits here; "
                    f"staged read-only copy for reviewers: `{staged}`)"
                )
            else:
                lines.append(f"  - {role}: `{original}` (original — apply edits here)")
        elif role == "draft":
            if staged:
                lines.append(
                    f"  - draft: `{original}` (draft input; staged read-only copy for reviewers: `{staged}` — "
                    "if reviewing an unwritten draft, update the in-chat draft)"
                )
            else:
                lines.append(f"  - draft: `{original}` (draft input)")
        else:
            if staged:
                lines.append(f"  - {role}: `{original}` (reference only; staged read-only copy for reviewers: `{staged}`)")
            else:
                lines.append(f"  - {role}: `{original}` (reference only)")
    return "\n".join(lines)


def _reviewers_table(reviewers: list[dict], run_dir: Path) -> str:
    return "\n".join(
        f"  - `{rv['name']}` — profile `{rv['profile']}` ({rv['kind']}); prompt `{run_dir}/prompts/{rv['profile']}.md`; "
        f"result `{run_dir}/reviews/{rv['profile']}.md`; scratch `{run_dir}/scratch/{rv['profile']}/`"
        for rv in reviewers
    )


def _copy_private_file(src: Path, dest: Path) -> None:
    if dest.exists() and os.path.samefile(src, dest):
        return
    with open(src, "rb") as fin:
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as fout:
            shutil.copyfileobj(fin, fout)


def prepare_design_review(
    opts: DesignReviewOptions,
    cfg: Config,
    herdr: Herdr,
    environ: Mapping[str, str],
    cwd: Path,
    runner_path: Path,
    *,
    which: Callable[[str], str | None] = shutil.which,
    run_id: str | None = None,
    now: Callable[[], float] = time.time,
) -> dict:
    """Preflight, create a design-review run directory, stage external docs, render prompts and caller.md."""
    warnings = list(cfg.warnings)
    kind_spec = spec_for("design-review")

    # ----- preflight
    try:
        workspace_id = check_herdr_env(herdr, environ, runner_path)
        workdir, is_git = resolve_workspace(cwd, require_git=False, allow_unsafe_root=False, environ=environ)
    except SessionError as e:
        raise DesignReviewError(str(e)) from e

    reviewers = _resolve_reviewers(cfg, opts)
    if not any(v is not None and v.strip() for v in (opts.design, opts.plan, opts.draft_file)):
        raise DesignReviewError("at least one review target is required: pass --design, --plan, or --draft-file")
    if opts.notes is not None and opts.notes_file is not None:
        raise DesignReviewError("--notes and --notes-file are mutually exclusive")

    input_files: dict[str, tuple[Path, Path]] = {}
    for role, raw in (
        ("design", opts.design),
        ("plan", opts.plan),
        ("draft", opts.draft_file),
        ("context", opts.context_file),
        ("notes", opts.notes_file),
    ):
        if raw is not None:
            input_files[role] = _resolve_input_file(raw, role, cwd)

    if "notes" in input_files:
        try:
            notes_raw = input_files["notes"][1].read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            raise DesignReviewError(f"cannot read notes file {opts.notes_file}: {e}") from e
    else:
        notes_raw = opts.notes or ""
    notes_clean = notes_raw.strip() or "(not provided)"
    notes_prompt = "\n\n" + notes_clean if "\n" in notes_clean else notes_clean

    usable: list[str] = []
    for pname in reviewers:
        kind = cfg.profiles[pname].kind
        if which(kind):
            usable.append(pname)
        else:
            warnings.append(f"reviewer '{pname}' skipped: executable '{kind}' not found in PATH")
    if not usable:
        raise DesignReviewError("no usable reviewers: none of the selected profiles has its executable in PATH")

    home = Path(environ.get("HOME") or Path.home())
    try:
        validate_agy_profiles(cfg, usable, workdir, home)
    except SessionError as e:
        raise DesignReviewError(str(e)) from e

    branch: str | None = None
    uncommitted: list[str] | None = None
    has_head = False
    if is_git:
        try:
            has_head = gitutil.ref_exists(workdir, "HEAD")
            if has_head:
                branch = gitutil.current_branch(workdir)
                uncommitted = gitutil.status_lines(workdir)
            else:
                branch = gitutil.unborn_branch(workdir)
                uncommitted = []
        except gitutil.GitError as e:
            raise DesignReviewError(str(e)) from e

    # design-review always uses one tab per reviewer, ignoring cfg.settings.layout.
    layout = "tabs"
    autodecide = cfg.settings.autodecide if opts.autodecide is None else opts.autodecide
    project = project_slug(workdir)
    runs_dir = (Path(cwd) / cfg.settings.runs_dir).resolve()
    project_dir = runs_dir / project
    warnings.extend(unfinished_runs(project_dir))

    # ----- run directory & staging
    run_id = run_id or new_run_id(kind_spec.id_prefix)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now()))
    run_dir = project_dir / f"{stamp}-{run_id}"
    try:
        run_dir.mkdir(parents=True, mode=0o700)
        run_dir.chmod(0o700)
        (run_dir / "prompts").mkdir()
        (run_dir / "reviews").mkdir()
        for pname in usable:
            (run_dir / "scratch" / pname).mkdir(parents=True)

        docs: dict[str, dict[str, str | None]] = {}
        for role, (raw_path, resolved_path) in input_files.items():
            staged_path, was_staged = stage_doc(raw_path, role, workdir, run_dir)
            docs[role] = {
                "original": str(resolved_path),
                "staged": str(staged_path) if was_staged else None,
                "path": str(staged_path),
            }

        reviewers_spec = [profile_spec(cfg, p, f"{run_id}-{p}", runs_dir, workdir) for p in usable]
        for spec in reviewers_spec:
            if spec["kind"] == "agy":
                spec["args"] = agy.prepare(
                    run_dir,
                    workdir,
                    runner_path,
                    spec["name"],
                    cfg.profiles[spec["profile"]].args,
                    home,
                    orchestrator=False,
                )

        run_json = {
            "version": __version__,
            "run_kind": "design-review",
            "is_git": is_git,
            "has_head": has_head,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "runs_dir": str(runs_dir),
            "repo": str(workdir),
            "project": project,
            "branch": branch,
            "uncommitted": uncommitted,
            "docs": docs,
            "notes": notes_clean,
            "autodecide": autodecide,
            "layout": layout,
            "checkin_sec": cfg.settings.checkin_sec,
            "close_agents_on_finish": cfg.settings.close_agents_on_finish,
            "herdr_session": environ.get("HERDR_SESSION") or None,
            "herdr_socket_path": environ.get("HERDR_SOCKET_PATH") or None,
            "workspace_id": workspace_id,
            "reviewers": reviewers_spec,
            "runner": str(runner_path),
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now())),
        }
        (run_dir / "run.json").write_text(json.dumps(run_json, indent=2, ensure_ascii=False), encoding="utf-8")
        write_opencode_config(run_dir, reviewers_spec, interactive=kind_spec.interactive_opencode)

        # ----- prompts
        if "design" in docs and "draft" in docs:
            design_ref = f"{_doc_reference(docs['design'])}; draft: {_doc_reference(docs['draft'])}"
        elif "design" in docs:
            design_ref = _doc_reference(docs["design"])
        elif "draft" in docs:
            design_ref = _doc_reference(docs["draft"])
        else:
            design_ref = "(not provided)"
        plan_ref = _doc_reference(docs["plan"]) if "plan" in docs else "(not provided)"
        context_ref = _doc_reference(docs["context"]) if "context" in docs else "(not provided)"

        heavy = exclusive_rules(runner_path)
        for rv in reviewers_spec:
            scratch_dir = run_dir / "scratch" / rv["profile"]
            text = render_file(PROMPTS_DIR / "design-reviewer.md", {
                "WORKDIR": str(workdir),
                "REVIEWER": rv["profile"],
                "DESIGN_REFERENCE": design_ref,
                "PLAN_REFERENCE": plan_ref,
                "CONTEXT_REFERENCE": context_ref,
                "NOTES": notes_prompt,
                "RESULT_PATH": str(run_dir / "reviews" / f"{rv['profile']}.md"),
                "SCRATCH_DIR": str(scratch_dir),
                "WORKSPACE_RULES": design_workspace_rules(is_git, workdir, scratch_dir),
                "EXCLUSIVE_RULES": heavy,
                "KIND_RULES": kind_rules(rv["kind"], "reviewer", runner_path),
            })
            (run_dir / "prompts" / f"{rv['profile']}.md").write_text(text, encoding="utf-8")

        caller_path = run_dir / "caller.md"
        caller_text = render_file(PROMPTS_DIR / "design-caller.md", {
            "RUN_ID": run_id,
            "RUN_DIR": str(run_dir),
            "RUNNER": str(runner_path),
            "WORKDIR": str(workdir),
            "IS_GIT": "true" if is_git else "false",
            "DOCS_BLOCK": _docs_block(docs),
            "REVIEWERS": _reviewers_table(reviewers_spec, run_dir),
            "AUTODECIDE": "true" if autodecide else "false",
            "CHECKIN_SEC": cfg.settings.checkin_sec,
            "SUPERVISION_RULES": supervision_rules(runner_path, run_dir, cfg.settings.checkin_sec),
        })
        caller_path.write_text(caller_text, encoding="utf-8")

        RunStatus.create(
            run_dir,
            run_id=run_id,
            run_kind="design-review",
            is_git=is_git,
            repo=str(workdir),
            branch=branch,
            autodecide=autodecide,
            layout=layout,
        )
    except (OSError, SessionError) as e:
        raise DesignReviewError(f"cannot write the run directory {run_dir}: {e}") from e
    except agy.AgyError as e:
        raise DesignReviewError(f"agy settings: {e}\nRun directory: {run_dir}") from e

    log = make_logger(run_dir / "runner.log", "design-review")
    log(f"run {run_id} prepared in {run_dir}; reviewers: {', '.join(usable)}")
    for prof in dict.fromkeys(usable):
        gone = left_out_add_dirs(cfg.profiles[prof].kind, cfg.profiles[prof].args, runs_dir, workdir)
        if gone:
            log(f"profile {prof}: --add-dir {shlex.join(gone)} left out: its agents' session --settings grant {runs_dir}")

    warn = update_latest_link(project_dir, run_dir, "design-review")
    if warn:
        warnings.append(warn)
        log(warn)

    return {
        "run_id": run_id,
        "run_dir": str(run_dir),
        "caller_prompt": str(caller_path),
        "workdir": str(workdir),
        "is_git": is_git,
        "branch": branch,
        "reviewers": [rv["profile"] for rv in reviewers_spec],
        "skipped": [p for p in reviewers if p not in usable],
        "docs": docs,
        "autodecide": autodecide,
        "layout": layout,
        "warnings": warnings,
        "hints": {
            "start": f"{runner_path} run start-reviewers --run {run_dir}",
            "caller": f"{runner_path} run caller --run {run_dir}",
            "status": f"{runner_path} status --kind design-review",
            "close": f"{runner_path} close --kind design-review",
        },
    }


class DesignReviewWorkflow(AgentPool):
    """Design/plan review workflow facade over the shared AgentPool engine."""

    def _track_drift(self) -> bool:
        return bool(self.run.get("is_git")) and bool(self.run.get("has_head", True))

    def start_reviewers(self) -> dict:
        return self.start_reviewers_pool(
            record_tree_hash=self._track_drift(),
            abort_on_place_error=True,
        )

    def collect(self) -> dict:
        return self.collect_reviewers(
            template_name="design-reviewer.md",
            check_drift=self._track_drift(),
        )

    def reviews(self) -> dict:
        reviews_out: dict[str, dict[str, str]] = {}
        missing: list[str] = []
        agents = self.status.agents_by_role("reviewer")
        by_profile: dict[str, dict] = {
            a["profile"]: a for a in agents.values() if isinstance(a.get("profile"), str)
        }
        ordered_profiles: list[str] = []
        for spec in self.run.get("reviewers") or []:
            prof = spec.get("profile")
            if isinstance(prof, str) and prof not in ordered_profiles:
                ordered_profiles.append(prof)
        for prof in by_profile:
            if prof not in ordered_profiles:
                ordered_profiles.append(prof)

        for profile in ordered_profiles:
            agent = by_profile.get(profile)
            if not agent or agent.get("state") != "collected":
                missing.append(profile)
                continue
            result_file = agent.get("result_file") or str(self.run_dir / "reviews" / f"{profile}.md")
            path = Path(result_file)
            if not path.is_file():
                missing.append(profile)
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                missing.append(profile)
                continue
            except OSError as e:
                raise RunnerError(f"cannot read review file {path}: {e}") from e
            reviews_out[profile] = {"path": str(path), "content": content}
        return {"reviews": reviews_out, "missing": missing}

    def caller(self) -> dict:
        path = self.run_dir / "caller.md"
        if not path.is_file():
            raise RunnerError(f"caller prompt not found: {path}")
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            raise RunnerError(f"cannot read caller prompt {path}: {e}") from e
        return {"path": str(path), "content": content}

    def _resolve_report_file(self, report_file: str) -> Path:
        text = report_file.strip()
        if not text:
            raise RunnerError("report file path cannot be empty")
        try:
            p = Path(text).expanduser()
            if not p.is_absolute():
                candidate = p if p.is_file() else Path(self.repo) / p
            else:
                candidate = p
            resolved = candidate.resolve()
            is_file = resolved.is_file()
        except (OSError, RuntimeError) as e:
            raise RunnerError(f"cannot access report file {report_file}: {e}") from e
        if not is_file:
            raise RunnerError(f"report file not found or not a regular file: {report_file}")
        return resolved

    def finish(self, report_file: str | None = None) -> dict:
        report_dest: Path | None = None
        if report_file is not None:
            src = self._resolve_report_file(report_file)
            dest = self.run_dir / "report.md"
            try:
                _copy_private_file(src, dest)
            except OSError as e:
                raise RunnerError(f"cannot copy report file {src} to {dest}: {e}") from e
            report_dest = dest

        self.status.set("waiting_for_user", False)
        try:
            self.status.set_phase("finished", allowed_phases=self.spec.phases)
        except StatusError as e:
            raise RunnerError(str(e)) from e
        reviews_count = sum(1 for a in self.status.agents_by_role("reviewer").values() if a["state"] == "collected")
        self.herdr.notification_show(
            "herdr-review: дизайн-ревью готово",
            body=f"{self.run_id}: отзывов {reviews_count}",
            sound="done",
        )
        stopped = self._stop_queue_holder()
        closed: list[str] = []
        if self.run.get("close_agents_on_finish"):
            closed, _, _, _ = self._close_all(self._agent_targets(), "finish")
        self._remove_scratch()
        self.status.save()
        result: dict = {"phase": "finished", "reviews": reviews_count, "closed": closed}
        if report_dest is not None:
            result["report"] = str(report_dest)
        if stopped:
            result["exclusive_stopped"] = stopped
        return result

    def start_fixer(self) -> dict:
        raise RunnerError("start-fixer is not supported for design-review runs")
