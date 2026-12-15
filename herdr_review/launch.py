"""herdr-review launch: preflight, run directory, orchestrator tab and agent."""
from __future__ import annotations

import json
import shlex
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from . import PROMPTS_DIR, __version__, agy, exclusive, gitutil
from .config import LAUNCH_ENV_PREFIX, Config
from .herdr import Herdr
from .kinds import left_out_add_dirs, startup_env
from .render import render_file, runner_cmd
from .scope import (
    ScopeError,
    exclusive_rules,
    fixer_skeleton,
    kind_rules,
    orchestrator_fixer_dialog_rule,
    orchestrator_scope,
    resolve_scope,
    reviewer_steps,
    supervision_rules,
    untracked_line,
)
from .session import (
    RUN_ID_ALPHABET,
    SessionError,
    basename_slug,
    check_herdr_env,
    collect_active_tab_labels,
    collect_secrets,
    derive_tab_title,
    disambiguate_tab_title,
    format_tab_label,
    make_logger,
    new_run_id,
    profile_spec,
    project_slug,
    resolve_workspace,
    reviewers_table,
    spec_for,
    start_single_tab_agent,
    unfinished_run_entries,
    unfinished_runs,
    update_latest_link,
    validate_agy_profiles,
    write_opencode_config,
)
from .status import RunStatus

TERMINAL_EXTRA_ORCH = " Do not stop until the run is finished."
ORCH_PROMPT_TIMEOUT_MS = 60000


class LaunchError(Exception):
    pass


@dataclass
class LaunchOptions:
    preset: str | None = None
    reviewers: list[str] | None = None
    orchestrator: str | None = None
    fixer: str | None = None
    base: str | None = None
    autodecide: bool | None = None
    layout: str | None = None
    description: str | None = None
    plan: str | None = None
    scope: str | None = None
    title: str | None = None
    focus: bool = False


def resolve_selection(cfg: Config, opts: LaunchOptions) -> tuple[list[str], str, str]:
    preset = None
    if opts.preset:
        preset = cfg.presets.get(opts.preset)
        if preset is None:
            raise LaunchError(f"preset '{opts.preset}' not found in config (have: {', '.join(cfg.presets) or 'none'})")
    elif "default" in cfg.presets:
        preset = cfg.presets["default"]
    reviewers = list(opts.reviewers) if opts.reviewers is not None else (list(preset.reviewers) if preset else [])
    orchestrator = opts.orchestrator or (preset.orchestrator if preset else "")
    fixer = opts.fixer or (preset.fixer if preset else "")
    if not reviewers:
        raise LaunchError("no reviewers selected: pass --reviewers or define presets.default")
    if not orchestrator:
        raise LaunchError("no orchestrator selected: pass --orchestrator or define presets.default")
    if not fixer:
        raise LaunchError("no fixer selected: pass --fixer or define presets.default")
    if len(set(reviewers)) != len(reviewers):
        raise LaunchError("duplicate reviewer profiles: " + ", ".join(reviewers))
    for name in [*reviewers, orchestrator, fixer]:
        if name not in cfg.profiles:
            raise LaunchError(f"unknown profile '{name}' (have: {', '.join(cfg.profiles)})")
    return reviewers, orchestrator, fixer


def plan_reference(plan: str | None, repo: Path, cwd: Path, run_dir: Path) -> str:
    """The plan as the prompts name it. A file outside the repository is copied into the run directory, which every
    agent may read: elsewhere an agent may have to ask, and an opencode orchestrator has nobody to answer. A path
    inside the repository, a path that names no file, and free text stay as given."""
    text = (plan or "").strip()
    if not text:
        return "(not provided)"
    try:
        source = (Path(cwd) / Path(text).expanduser()).resolve()
        if not source.is_file() or source.is_relative_to(Path(repo).resolve()):
            return text
        copy = run_dir / "plan" / source.name
        copy.parent.mkdir(exist_ok=True)
        shutil.copyfile(source, copy)
    except (OSError, ValueError):
        return text
    return f"{copy} (a copy of {source})"


def _unfinished_runs(project_dir: Path) -> list[str]:
    return [f"{name} ({phase})" for _, name, phase in unfinished_run_entries(project_dir)]


def launch(
    opts: LaunchOptions,
    cfg: Config,
    herdr: Herdr,
    environ: Mapping[str, str],
    cwd: Path,
    runner_path: Path,
    which: Callable[[str], str | None] = shutil.which,
    run_id: str | None = None,
    now: Callable[[], float] = time.time,
) -> dict:
    warnings = list(cfg.warnings)
    kind_spec = spec_for("review")

    # ----- preflight
    try:
        workspace_id = check_herdr_env(herdr, environ, runner_path)
        repo, _ = resolve_workspace(cwd, require_git=True, environ=environ)
    except SessionError as e:
        raise LaunchError(str(e)) from e
    reviewers, orch_profile, fixer_profile = resolve_selection(cfg, opts)
    for role, pname in (("orchestrator", orch_profile), ("fixer", fixer_profile)):
        kind = cfg.profiles[pname].kind
        if not which(kind):
            raise LaunchError(f"{role} profile '{pname}': executable '{kind}' not found in PATH")
    usable = []
    for pname in reviewers:
        kind = cfg.profiles[pname].kind
        if which(kind):
            usable.append(pname)
        else:
            warnings.append(f"reviewer '{pname}' skipped: executable '{kind}' not found in PATH")
    if not usable:
        raise LaunchError("no usable reviewers: none of the selected profiles has its executable in PATH")
    home = Path(environ.get("HOME") or Path.home())
    try:
        validate_agy_profiles(cfg, [*usable, orch_profile, fixer_profile], repo, home)
    except SessionError as e:
        raise LaunchError(str(e)) from e
    try:
        base = opts.base or gitutil.detect_base(repo)
        mb = gitutil.merge_base(repo, base)
        head = gitutil.head_commit(repo)
        branch = gitutil.current_branch(repo)
        uncommitted = gitutil.status_lines(repo)
        scope = resolve_scope(opts.scope or cfg.settings.scope, gitutil.committed_changes(repo, mb), bool(uncommitted), base, mb)
        untracked = gitutil.untracked_files(repo) if scope == "worktree" else []
    except (gitutil.GitError, ScopeError) as e:
        raise LaunchError(str(e)) from e
    layout = opts.layout or cfg.settings.layout
    autodecide = cfg.settings.autodecide if opts.autodecide is None else opts.autodecide
    project = project_slug(repo)
    # The orchestrator tab starts in the repository root, so every path it is handed must be absolute.
    runs_dir = (Path(cwd) / cfg.settings.runs_dir).resolve()
    project_dir = runs_dir / project
    warnings.extend(unfinished_runs(project_dir))

    # ----- run directory
    run_id = run_id or new_run_id(kind_spec.id_prefix)
    description = (opts.description or "").strip() or "(not provided)"
    plan_for_title: str | Path | None = opts.plan
    if isinstance(opts.plan, str) and opts.plan.strip() and "\n" not in opts.plan and "\r" not in opts.plan:
        try:
            cand = Path(opts.plan.strip()).expanduser()
            if not cand.is_absolute():
                cand = Path(cwd) / cand
            if cand.is_file():
                plan_for_title = cand
        except (OSError, RuntimeError, ValueError):
            pass
    raw_tab_title = derive_tab_title(
        "review",
        explicit_title=opts.title,
        plan_path=plan_for_title,
        branch=branch,
        description=description,
        workdir=repo,
        run_id=run_id,
        multi_model=True,
    )
    active_labels = collect_active_tab_labels(herdr, runs_dir, environ)
    tab_title = disambiguate_tab_title(
        "review",
        raw_tab_title,
        active_labels=active_labels,
        workdir=repo,
        run_id=run_id,
        tab_prefix=kind_spec.tab_prefix,
        roles_profiles=[("orchestrator", None), ("fixer", None), *(("reviewer", p) for p in usable)],
        multi_model=True,
    )
    orch_tab_label = format_tab_label(
        "review",
        tab_title,
        run_id=run_id,
        tab_prefix=kind_spec.tab_prefix,
        role="orchestrator",
        multi_model=True,
    )
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now()))
    run_dir = project_dir / f"{stamp}-{run_id}"
    listing = run_dir / "uncommitted.txt"
    untracked_listing = run_dir / "untracked.txt"
    try:
        run_dir.mkdir(parents=True, mode=0o700)
        run_dir.chmod(0o700)
        (run_dir / "prompts").mkdir()
        (run_dir / "reviews").mkdir()
        for pname in usable:
            (run_dir / "scratch" / pname).mkdir(parents=True)
        listing.write_text("".join(f"{line}\n" for line in uncommitted), encoding="utf-8")
        if scope == "worktree":
            untracked_listing.write_text("".join(f"{untracked_line(f)}\n" for f in untracked), encoding="utf-8")
        reviewers_spec = [profile_spec(cfg, p, f"{run_id}-{p}", runs_dir, repo) for p in usable]
        orch = profile_spec(cfg, orch_profile, f"{run_id}-orch", runs_dir, repo)
        fixer = profile_spec(cfg, fixer_profile, f"{run_id}-fixer", runs_dir, repo)
        for spec in (*reviewers_spec, orch, fixer):
            if spec["kind"] == "agy":
                # The fixer too: the runner starts it later with the args of run.json.
                spec["args"] = agy.prepare(run_dir, repo, runner_path, spec["name"], cfg.profiles[spec["profile"]].args, home,
                                           orchestrator=spec is orch)
        plan_ref = plan_reference(opts.plan, repo, cwd, run_dir)
        run_json = {
            "version": __version__,
            "run_kind": "review",
            "is_git": True,
            "run_id": run_id,
            "tab_title": tab_title,
            "run_dir": str(run_dir),
            "runs_dir": str(runs_dir),
            "repo": str(repo),
            "project": project,
            "branch": branch,
            "base": base,
            "merge_base": mb,
            "head": head,
            "scope": scope,
            "uncommitted": uncommitted,
            "description": description,
            "plan": plan_ref,
            "autodecide": autodecide,
            "layout": layout,
            "checkin_sec": cfg.settings.checkin_sec,
            "close_agents_on_finish": cfg.settings.close_agents_on_finish,
            # herdr IDs such as `w1:t2` are per server: `close` must run in this session to mean these tabs.
            "herdr_session": environ.get("HERDR_SESSION") or None,
            "herdr_socket_path": environ.get("HERDR_SOCKET_PATH") or None,
            "workspace_id": workspace_id,
            "reviewers": reviewers_spec,
            "orchestrator": orch,
            "fixer": fixer,
            "runner": str(runner_path),
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now())),
        }
        (run_dir / "run.json").write_text(json.dumps(run_json, indent=2, ensure_ascii=False), encoding="utf-8")
        write_opencode_config(run_dir, (*reviewers_spec, orch, fixer), interactive=kind_spec.interactive_opencode)

        # ----- prompts
        steps = reviewer_steps(scope, mb, uncommitted, untracked, listing, untracked_listing)
        heavy = exclusive_rules(runner_path)
        for rv in reviewers_spec:
            text = render_file(PROMPTS_DIR / "reviewer.md", {
                "DESCRIPTION": description,
                "PLAN_REFERENCE": plan_ref,
                "REPO": str(repo),
                "BASE_REF": base,
                "MERGE_BASE": mb,
                "RESULT_PATH": str(run_dir / "reviews" / f"{rv['profile']}.md"),
                "REVIEWER": rv["profile"],
                "SCOPE_STEPS": steps,
                "SCRATCH_DIR": str(run_dir / "scratch" / rv["profile"]),
                "EXCLUSIVE_RULES": heavy,
                "KIND_RULES": kind_rules(rv["kind"], "reviewer", runner_path),
            })
            (run_dir / "prompts" / f"{rv['profile']}.md").write_text(text, encoding="utf-8")
        orch_text = render_file(PROMPTS_DIR / "orchestrator.md", {
            "RUN_DIR": str(run_dir),
            "RUNNER": runner_cmd(runner_path),
            "RUN_ID": run_id,
            "REPO": str(repo),
            "BRANCH": branch,
            "BASE_REF": base,
            "MERGE_BASE": mb,
            "START_HEAD": head,
            "SCOPE": orchestrator_scope(scope, mb),
            "UNCOMMITTED_COUNT": len(uncommitted),
            "REVIEWERS": reviewers_table(reviewers_spec, run_dir),
            "ORCH_NAME": orch["name"],
            "FIXER_NAME": fixer["name"],
            "FIXER_PROFILE": fixer_profile,
            "AUTODECIDE": "true" if autodecide else "false",
            "LAYOUT": layout,
            "CHECKIN_SEC": cfg.settings.checkin_sec,
            "DESCRIPTION": description,
            "PLAN_REFERENCE": plan_ref,
            "FIXER_AUTO_SKELETON": fixer_skeleton("auto", scope, run_dir, runner_path, agent_kind=fixer["kind"]),
            "FIXER_DECISION_SKELETON": fixer_skeleton("decision", scope, run_dir, runner_path, agent_kind=fixer["kind"]),
            "KIND_RULES": kind_rules(orch["kind"], "orchestrator", runner_path),
            "SUPERVISION_RULES": supervision_rules(
                runner_path,
                run_dir,
                cfg.settings.checkin_sec,
                fixer_rule=orchestrator_fixer_dialog_rule(run_dir, fixer["name"]),
            ),
        })
        (run_dir / "orchestrator.md").write_text(orch_text, encoding="utf-8")
        status = RunStatus.create(
            run_dir, run_id=run_id, tab_title=tab_title, repo=str(repo), branch=branch, base=base, merge_base=mb,
            autodecide=autodecide, layout=layout,
        )
    except OSError as e:
        raise LaunchError(f"cannot write the run directory {run_dir}: {e}") from e
    except agy.AgyError as e:       # the profile's --settings file changed since the preflight
        raise LaunchError(f"agy settings: {e}\nRun directory: {run_dir}") from e

    # ----- herdr: log into runner.log from here on, mask profile secrets
    log = make_logger(run_dir / "runner.log", "launch")
    log(f"run {run_id} created in {run_dir}; reviewers: {', '.join(usable)}")
    herdr.log = log
    herdr.mask_values = collect_secrets(cfg, environ)
    env_all = {"HERDR_REVIEW_RUN": str(run_dir), "GIT_OPTIONAL_LOCKS": "0"}
    for key in ("HERDR_REVIEW_CONFIG", "XDG_CONFIG_HOME"):
        if key in environ:
            env_all[key] = environ[key]
    selected = [*usable, orch_profile, fixer_profile]
    for prof in dict.fromkeys(selected):
        gone = left_out_add_dirs(cfg.profiles[prof].kind, cfg.profiles[prof].args, runs_dir, repo)
        if gone:
            log(f"profile {prof}: --add-dir {shlex.join(gone)} left out: its agents' session --settings grant {runs_dir}")
    refs = list(dict.fromkeys(ref for prof in selected for ref in cfg.profiles[prof].env_refs))
    for name in refs:
        if name in environ:
            env_all[name] = environ[name]
    env_all.update(startup_env(orch["kind"], run_dir, interactive=kind_spec.interactive_opencode))
    env_all.update(cfg.profiles[orch_profile].env)
    # The runner expands the profiles' ${VAR} again, in this tab (config.launch_environ): a variable that this tab
    # sets to a value of its own keeps its launch value under LAUNCH_ENV_PREFIX.
    for name in refs:
        if name in environ and env_all[name] != environ[name]:
            env_all[LAUNCH_ENV_PREFIX + name] = environ[name]
    env_all[exclusive.AGENT_ENV] = orch["name"]

    prompt_text = render_file(PROMPTS_DIR / "terminal.md", {"FILE": str(run_dir / "orchestrator.md")}).strip() + TERMINAL_EXTRA_ORCH

    def record_orchestrator(tab_id: str, pane_id: str, terminal_id: str | None) -> None:
        status.set("orchestrator", {
            "name": orch["name"],
            "profile": orch_profile,
            "kind": orch["kind"],
            "tab": tab_id,
            "pane": pane_id,
            "tab_label": orch_tab_label,
            "terminal_id": terminal_id,
        })
        status.save()

    try:
        tab_id, pane_id = start_single_tab_agent(
            herdr=herdr,
            status=status,
            run_dir=run_dir,
            workspace_id=workspace_id,
            workdir=repo,
            spec=orch,
            tab_label=orch_tab_label,
            env=env_all,
            prompt_text=prompt_text,
            role_label="orchestrator",
            log=log,
            on_tab_created=record_orchestrator,
            timeout_ms=ORCH_PROMPT_TIMEOUT_MS,
        )
    except SessionError as e:
        raise LaunchError(str(e)) from e

    warn = update_latest_link(project_dir, run_dir, "review")
    if warn:
        warnings.append(warn)
        log(warn)
    status.set_phase("reviewing", allowed_phases=kind_spec.phases)
    if opts.focus:
        herdr.tab_focus(tab_id)
    return {
        "run_id": run_id,
        "run_dir": str(run_dir),
        "tab_title": tab_title,
        "tab_label": orch_tab_label,
        "orchestrator": orch["name"],
        "tab": tab_id,
        "pane": pane_id,
        "reviewers": [rv["profile"] for rv in reviewers_spec],
        "skipped": [p for p in reviewers if p not in usable],
        "base": base,
        "merge_base": mb,
        "scope": scope,
        "uncommitted": uncommitted,
        "untracked": {"files": len(untracked), "skipped": sum(1 for f in untracked if f.skip)} if scope == "worktree" else None,
        "autodecide": autodecide,
        "layout": layout,
        "warnings": warnings,
        "hints": {"focus": f"herdr agent focus {orch['name']}", "status": f"{runner_cmd(runner_path)} status latest"},
    }
