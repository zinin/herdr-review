"""Execution delegation workflow: launch_delegate() and DelegateWorkflow(AgentPool)."""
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
from .config import LAUNCH_ENV_PREFIX, Config
from .herdr import Herdr
from .kinds import left_out_add_dirs, startup_env
from .pool import AGY_CONFIRM_REASON, AgentPool, RunnerError
from .render import render_file, runner_cmd
from .scope import kind_rules
from .session import (
    SessionError,
    check_herdr_env,
    collect_active_tab_labels,
    collect_secrets,
    derive_tab_title,
    disambiguate_tab_title,
    doc_reference,
    format_tab_label,
    make_logger,
    new_run_id,
    profile_spec,
    project_slug,
    resolve_input_file,
    resolve_workspace,
    spec_for,
    stage_doc,
    stage_text,
    start_single_tab_agent,
    unfinished_runs,
    update_latest_link,
    validate_agy_profiles,
    write_opencode_config,
)
from .status import RunStatus, StatusError

DELEGATE_PROMPT_TIMEOUT_MS = 60000
PLAN_IN_REPO_FALLBACK = "(none — plan is inside the workspace)"

SKILL_FOR_MODE: dict[str, str] = {
    "subagent": "superpowers:subagent-driven-development",
    "native": "superpowers:executing-plans",
}

_SUBAGENT_GATE_RULES: dict[str, str] = {
    "subagent": (
        "In `subagent` mode you must ALSO verify that a live subagent dispatch tool is available in this harness."
    ),
    "native": (
        "In `native` mode, subagent dispatch is not required — only the required skill must be available."
    ),
}


class DelegateError(Exception):
    pass


@dataclass
class DelegateOptions:
    profile: str
    mode: str
    plan: str
    design: str | None = None
    context_file: str | None = None
    instructions: str | None = None
    instructions_file: str | None = None
    title: str | None = None
    focus: bool = False


def launch_delegate(
    opts: DelegateOptions,
    cfg: Config,
    herdr: Herdr,
    environ: Mapping[str, str],
    cwd: Path,
    runner_path: Path,
    *,
    which: Callable[[str], str | None] = shutil.which,
    run_id: str | None = None,
    now: Callable[[], float] = time.time,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    agy_poll_sec: float | None = None,
) -> dict:
    """Preflight, prepare handoff & interactive harness config, launch 1 delegated herdr tab, and return summary."""
    warnings = list(cfg.warnings)
    kind_spec = spec_for("delegate")

    # ----- preflight
    try:
        workspace_id = check_herdr_env(herdr, environ, runner_path)
        workdir, is_git = resolve_workspace(cwd, require_git=False, allow_unsafe_root=False, environ=environ)
    except SessionError as e:
        raise DelegateError(str(e)) from e

    if not opts.profile or not opts.profile.strip():
        raise DelegateError("profile is required")
    if opts.profile not in cfg.profiles:
        raise DelegateError(f"unknown profile '{opts.profile}' (have: {', '.join(cfg.profiles)})")
    if opts.mode not in SKILL_FOR_MODE:
        raise DelegateError(f"invalid mode '{opts.mode}' (allowed: {', '.join(SKILL_FOR_MODE)})")
    if not opts.plan or not opts.plan.strip():
        raise DelegateError("plan file is required")
    if opts.instructions is not None and opts.instructions_file is not None:
        raise DelegateError("--instructions and --instructions-file are mutually exclusive")

    try:
        plan_input = resolve_input_file(opts.plan, "plan", cwd)
        optional_inputs: dict[str, tuple[Path, Path]] = {}
        for role, raw in (
            ("design", opts.design),
            ("context", opts.context_file),
            ("instructions", opts.instructions_file),
        ):
            if raw is not None:
                optional_inputs[role] = resolve_input_file(raw, role, cwd)
    except SessionError as e:
        raise DelegateError(str(e)) from e

    kind = cfg.profiles[opts.profile].kind
    if not which(kind):
        raise DelegateError(f"profile '{opts.profile}': executable '{kind}' not found in PATH")

    home = Path(environ.get("HOME") or Path.home())
    try:
        validate_agy_profiles(cfg, [opts.profile], workdir, home)
    except SessionError as e:
        raise DelegateError(str(e)) from e

    branch: str | None = None
    head: str | None = None
    uncommitted: list[str] | None = None
    if is_git:
        try:
            if gitutil.ref_exists(workdir, "HEAD"):
                branch = gitutil.current_branch(workdir)
                head = gitutil.head_commit(workdir)
            else:
                branch = gitutil.unborn_branch(workdir)
                head = None
            uncommitted = gitutil.status_lines(workdir)
        except gitutil.GitError as e:
            raise DelegateError(str(e)) from e

    project = project_slug(workdir)
    runs_dir = (Path(cwd) / cfg.settings.runs_dir).resolve()
    project_dir = runs_dir / project
    warnings.extend(unfinished_runs(project_dir))

    # ----- run directory, staging, and handoff prompt
    run_id = run_id or new_run_id(kind_spec.id_prefix)
    raw_tab_title = derive_tab_title(
        "delegate",
        explicit_title=opts.title,
        plan_path=plan_input[0],
        design_path=optional_inputs["design"][0] if "design" in optional_inputs else None,
        branch=branch,
        workdir=workdir,
        run_id=run_id,
        multi_model=False,
    )
    active_labels = collect_active_tab_labels(herdr, runs_dir, environ)
    tab_title = disambiguate_tab_title(
        "delegate",
        raw_tab_title,
        active_labels=active_labels,
        workdir=workdir,
        run_id=run_id,
        tab_prefix=kind_spec.tab_prefix,
        roles_profiles=[("delegate", opts.profile)],
        multi_model=False,
    )
    tab_label = format_tab_label(
        "delegate",
        tab_title,
        run_id=run_id,
        tab_prefix=kind_spec.tab_prefix,
        role="delegate",
        profile=opts.profile,
        multi_model=False,
    )
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now()))
    run_dir = project_dir / f"{stamp}-{run_id}"
    skill_name = SKILL_FOR_MODE[opts.mode]
    skill_bare_name = skill_name.split(":", 1)[-1]
    try:
        run_dir.mkdir(parents=True, mode=0o700)
        run_dir.chmod(0o700)

        docs: dict[str, dict[str, str | None]] = {}
        raw_plan, resolved_plan = plan_input
        plan_staged_path, plan_was_staged = stage_doc(raw_plan, "plan", workdir, run_dir)
        if plan_was_staged:
            plan_canonical = os.path.abspath(raw_plan)
            plan_fallback = str(plan_staged_path)
        else:
            plan_canonical = resolved_plan.relative_to(workdir.resolve()).as_posix()
            plan_fallback = PLAN_IN_REPO_FALLBACK
        docs["plan"] = {
            "original": str(resolved_plan),
            "canonical": plan_canonical,
            "staged": str(plan_staged_path) if plan_was_staged else None,
            "path": str(plan_staged_path),
        }

        for role, (raw_path, resolved_path) in optional_inputs.items():
            staged_path, was_staged = stage_doc(raw_path, role, workdir, run_dir)
            docs[role] = {
                "original": str(resolved_path),
                "staged": str(staged_path) if was_staged else None,
                "path": str(staged_path),
            }

        if opts.instructions is not None and opts.instructions.strip():
            instr_path = stage_text(opts.instructions.strip() + "\n", run_dir, "docs/instructions.md")
            docs["instructions"] = {
                "original": None,
                "staged": str(instr_path),
                "path": str(instr_path),
            }

        worker = profile_spec(cfg, opts.profile, f"{run_id}-{opts.profile}", runs_dir, workdir)
        if worker["kind"] == "agy":
            worker["args"] = agy.prepare(
                run_dir,
                workdir,
                runner_path,
                worker["name"],
                cfg.profiles[opts.profile].args,
                home,
                orchestrator=False,
                extra_allow=agy.delegate_rules(runner_path),
            )

        run_json = {
            "version": __version__,
            "run_kind": "delegate",
            "is_git": is_git,
            "run_id": run_id,
            "tab_title": tab_title,
            "run_dir": str(run_dir),
            "runs_dir": str(runs_dir),
            "repo": str(workdir),
            "project": project,
            "branch": branch,
            "head": head,
            "uncommitted": uncommitted,
            "mode": opts.mode,
            "skill": skill_name,
            "layout": "tabs",
            "close_agents_on_finish": cfg.settings.close_agents_on_finish,
            "herdr_session": environ.get("HERDR_SESSION") or None,
            "herdr_socket_path": environ.get("HERDR_SOCKET_PATH") or None,
            "workspace_id": workspace_id,
            "worker": worker,
            "docs": docs,
            "runner": str(runner_path),
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now())),
        }
        (run_dir / "run.json").write_text(json.dumps(run_json, indent=2, ensure_ascii=False), encoding="utf-8")
        write_opencode_config(run_dir, [worker], interactive=kind_spec.interactive_opencode)

        design_ref = doc_reference(docs["design"]) if "design" in docs else "(not provided)"
        context_ref = doc_reference(docs["context"]) if "context" in docs else "(not provided)"
        instructions_ref = doc_reference(docs["instructions"]) if "instructions" in docs else "(not provided)"

        handoff_path = run_dir / "handoff.md"
        handoff_text = render_file(PROMPTS_DIR / "delegate.md", {
            "RUN_ID": run_id,
            "RUN_DIR": str(run_dir),
            "RUNNER": runner_cmd(runner_path),
            "WORKDIR": str(workdir),
            "BRANCH": branch if branch is not None else "none — not a git repository",
            "PROFILE": opts.profile,
            "AGENT_NAME": worker["name"],
            "MODE": opts.mode,
            "SKILL_NAME": skill_name,
            "SKILL_BARE_NAME": skill_bare_name,
            "SUBAGENT_GATE_RULE": _SUBAGENT_GATE_RULES[opts.mode],
            "PLAN_CANONICAL": plan_canonical,
            "PLAN_FALLBACK": plan_fallback,
            "DESIGN_REFERENCE": design_ref,
            "CONTEXT_REFERENCE": context_ref,
            "INSTRUCTIONS_REFERENCE": instructions_ref,
            "KIND_RULES": kind_rules(worker["kind"], "delegate", runner_path),
        })
        handoff_path.write_text(handoff_text, encoding="utf-8")

        status = RunStatus.create(
            run_dir,
            run_id=run_id,
            run_kind="delegate",
            tab_title=tab_title,
            is_git=is_git,
            repo=str(workdir),
            branch=branch,
            mode=opts.mode,
            skill=skill_name,
            layout="tabs",
        )
    except (OSError, SessionError) as e:
        raise DelegateError(f"cannot write the run directory {run_dir}: {e}") from e
    except agy.AgyError as e:
        raise DelegateError(f"agy settings: {e}\nRun directory: {run_dir}") from e

    # ----- herdr: clean interactive tab env, log into runner.log, mask profile secrets
    log = make_logger(run_dir / "runner.log", "delegate")
    log(f"run {run_id} created in {run_dir}; profile: {opts.profile} ({worker['kind']}), mode: {opts.mode}")
    herdr.log = log
    herdr.mask_values = collect_secrets(cfg, environ)
    gone = left_out_add_dirs(worker["kind"], cfg.profiles[opts.profile].args, runs_dir, workdir)
    if gone:
        log(f"profile {opts.profile}: --add-dir {shlex.join(gone)} left out: its agents' session --settings grant {runs_dir}")

    # Clean interactive tab env: never HERDR_REVIEW_RUN, HERDR_REVIEW_AGENT, or GIT_OPTIONAL_LOCKS;
    # carries the profiles' ${VAR} values so runner commands in the tab can load the config and mask secrets.
    tab_env: dict[str, str] = {}
    for key in ("HERDR_REVIEW_CONFIG", "XDG_CONFIG_HOME"):
        if key in environ:
            tab_env[key] = environ[key]
    forbidden_env = {"HERDR_REVIEW_RUN", "HERDR_REVIEW_AGENT", "GIT_OPTIONAL_LOCKS"}
    refs = [name for name in dict.fromkeys(cfg.env_var_refs) if name not in forbidden_env]
    for name in refs:
        if name in environ:
            tab_env[name] = environ[name]
    tab_env.update(startup_env(worker["kind"], run_dir, interactive=kind_spec.interactive_opencode))
    tab_env.update(cfg.profiles[opts.profile].env)
    for name in refs:
        if name in environ and tab_env[name] != environ[name]:
            tab_env[LAUNCH_ENV_PREFIX + name] = environ[name]

    prompt_text = render_file(PROMPTS_DIR / "terminal.md", {"FILE": str(handoff_path)}).strip()

    def record_worker(tab_id: str, pane_id: str, terminal_id: str | None) -> None:
        status.add_agent(
            worker["name"],
            role="delegate",
            profile=opts.profile,
            kind=worker["kind"],
            state="starting",
            tab=tab_id,
            pane=pane_id,
            tab_label=tab_label,
            terminal_id=terminal_id,
            result_file=None,
        )

    try:
        tab_id, pane_id = start_single_tab_agent(
            herdr=herdr,
            status=status,
            run_dir=run_dir,
            workspace_id=workspace_id,
            workdir=workdir,
            spec=worker,
            tab_label=tab_label,
            env=tab_env,
            prompt_text=prompt_text,
            role_label="delegate",
            log=log,
            on_tab_created=record_worker,
            timeout_ms=DELEGATE_PROMPT_TIMEOUT_MS,
            clock=clock,
            sleep=sleep,
            agy_poll_sec=agy_poll_sec,
        )
    except SessionError as e:
        raise DelegateError(str(e)) from e

    found = status.transition_phase(
        ("starting",),
        "delegated",
        allowed_phases=kind_spec.phases,
        agents={worker["name"]: {"prompted": True, "state": "working"}},
    )
    if found is not None:
        log(f"run moved to phase {found} before the launch finished; left as is")

    warn = update_latest_link(project_dir, run_dir, "delegate")
    if warn:
        warnings.append(warn)
        log(warn)
    if opts.focus:
        herdr.tab_focus(tab_id)

    return {
        "run_id": run_id,
        "run_dir": str(run_dir),
        "tab_title": tab_title,
        "tab_label": tab_label,
        "handoff_prompt": str(handoff_path),
        "workdir": str(workdir),
        "is_git": is_git,
        "branch": branch,
        "head": head,
        "agent": worker["name"],
        "profile": opts.profile,
        "kind": worker["kind"],
        "mode": opts.mode,
        "skill": skill_name,
        "phase": found or "delegated",
        "tab": tab_id,
        "pane": pane_id,
        "docs": docs,
        "warnings": warnings,
        "hints": {
            "focus": f"herdr agent focus {worker['name']}",
            "status": f"{runner_cmd(runner_path)} status --kind delegate",
            "close": f"{runner_cmd(runner_path)} close --kind delegate",
            "finish": f"{runner_cmd(runner_path)} run finish --run {run_dir}",
        },
    }


class DelegateWorkflow(AgentPool):
    """Delegated execution workflow facade over the shared AgentPool engine."""

    def _worker_name(self) -> str | None:
        delegates = self.status.agents_by_role("delegate")
        if delegates:
            return next(iter(delegates))
        worker = self.run.get("worker") or {}
        name = worker.get("name")
        if isinstance(name, str) and name in self.status.data.get("agents", {}):
            return name
        return None

    def _worker_profile(self, name: str | None = None) -> str:
        if name and name in self.status.data.get("agents", {}):
            prof = self.status.agent(name).get("profile")
            if isinstance(prof, str) and prof:
                return prof
        worker = self.run.get("worker") or {}
        prof = worker.get("profile")
        return prof if isinstance(prof, str) and prof else "delegate"

    def _label(self, name: str, state: str) -> str:
        a = self.status.agent(name)
        if a.get("role") == "delegate":
            if state in ("starting", "working", "prompt_stalled"):
                return self._base_label(name)
            if state == "done":
                return f"{self._base_label(name)} ✓"
        return super()._label(name, state)

    def _relabel_worker(self, suffix: str, name: str | None = None) -> None:
        worker_name = name or self._worker_name()
        if not worker_name:
            return
        a = self.status.agent(worker_name)
        label = f"{self._base_label(worker_name)}{suffix}"
        if self.layout == "tabs" and a.get("tab"):
            self._rename_tab_if_ours(a["tab"], label)
        elif a.get("pane"):
            self.herdr.pane_rename(a["pane"], label)

    def finish(self) -> dict:
        self._reload()
        phase = self.status.data.get("phase")
        if phase not in ("starting", "delegated", "aborted"):
            raise RunnerError(
                f"cannot finish delegate run {self.run_id} in phase '{phase}' (expected starting, delegated or aborted)"
            )
        if self.run.get("is_git"):
            if self.run.get("head") is None:
                try:
                    if gitutil.ref_exists(self.repo, "HEAD"):
                        launched_branch = self.run.get("branch")
                        now_branch = gitutil.current_branch(self.repo)
                        if not launched_branch or now_branch == launched_branch:
                            recorded = gitutil.commit_hashes(self.repo, "HEAD")
                        else:
                            self.log(
                                f"finish: the branch was switched during the run "
                                f"(launched on {launched_branch}, now on {now_branch}); recording no commits"
                            )
                            recorded = []
                    else:
                        recorded = []
                except gitutil.GitError as e:
                    self.log(f"finish: cannot read the commit list from git: {e}")
                    recorded = []
            else:
                computed = self._log_commits()
                recorded = [] if computed is None else computed
        else:
            recorded = []

        worker_name = self._worker_name()
        try:
            found = self.status.transition_phase(
                ("starting", "delegated", "aborted"),
                "finished",
                allowed_phases=self.spec.phases,
                fields={"commits": recorded, "waiting_for_user": False, "abort_reason": None},
                agents={worker_name: {"state": "done", "background": None}} if worker_name is not None else None,
            )
        except StatusError as e:
            raise RunnerError(str(e)) from e
        if found is not None:
            raise RunnerError(f"cannot finish delegate run {self.run_id}: it is in phase '{found}' now")
        if worker_name is not None:
            self._relabel(worker_name, "done")

        profile = self._worker_profile(worker_name)
        self.herdr.notification_show(
            "herdr-review: план выполнен",
            body=f"{self._notification_tag()} ({profile}): готово, коммитов {len(recorded)}",
            sound="done",
        )
        # Never close the delegated tab even when close_agents_on_finish is True (spec.auto_close_allowed is False).
        return {"phase": "finished", "commits": list(recorded), "closed": []}

    def fail(self, name: str, reason: str) -> dict:
        self._reload()
        phase = self.status.data.get("phase")
        if phase not in ("starting", "delegated", "aborted"):
            raise RunnerError(
                f"cannot fail delegate run {self.run_id} in phase '{phase}' (expected starting, delegated or aborted)"
            )
        self._agent(name)
        last_screen = self._last_screen(name)
        try:
            found = self.status.transition_phase(
                ("starting", "delegated", "aborted"),
                "failed",
                allowed_phases=self.spec.phases,
                fields={"waiting_for_user": False, "abort_reason": None},
                agents={name: {"state": "failed", "reason": reason, "last_screen": last_screen, "background": None}},
            )
        except StatusError as e:
            raise RunnerError(str(e)) from e
        if found is not None:
            raise RunnerError(f"cannot fail delegate run {self.run_id}: it is in phase '{found}' now")
        self._relabel(name, "failed")

        profile = self._worker_profile(name)
        self.herdr.notification_show(
            "herdr-review: ошибка делегирования",
            body=f"{self._notification_tag()} ({profile}): {reason}",
            sound="done",
        )
        return {"name": name, "state": "failed", "phase": "failed", "reason": reason}

    def notify(self, title: str, body: str | None = None, sound: str | None = None) -> dict:
        result = super().notify(title, body, sound, relabel_orch=False)
        if sound == "request":
            self._relabel_worker(" ❓")
        return result

    def close(self, force: bool = False, environ: Mapping[str, str] | None = None) -> dict:
        environ = {} if environ is None else environ
        self._check_session(environ)
        self._reload()
        if self.status.data.get("phase") == "delegated":
            worker_name = self._worker_name()
            tab = self.status.agent(worker_name).get("tab") if worker_name else None
            if tab and self._check_tab(tab, "close") == "gone":
                self.status.transition_phase(
                    ("delegated",),
                    "aborted",
                    allowed_phases=self.spec.phases,
                    fields={"abort_reason": "tab already closed", "waiting_for_user": False},
                    agents={worker_name: {"state": "gone", "reason": "tab already closed"}},
                )
        return super().close(force=force, environ=environ)

    def phase(self, name: str) -> dict:
        if name == "failed":
            raise RunnerError("use run fail, not run phase failed")
        out = super().phase(name)
        self._relabel_worker("")
        return out

    def prompt(self, name: str, file: str | None = None, retry: bool = False) -> dict:
        self._reload()
        if self.status.data.get("phase") == "finished":
            raise RunnerError(f"delegate run {self.run_id} is already finished; launch a new delegation instead")
        out = super().prompt(name, file=file, retry=retry)
        accepted = not out.get("held") and (
            out.get("state") == "working"
            or (
                out.get("state") == "blocked"
                and out.get("reason") == AGY_CONFIRM_REASON
                and bool(self.status.agent(name).get("prompted"))
            )
        )
        if accepted:
            found = self.status.transition_phase(
                ("aborted", "failed"),
                "delegated",
                allowed_phases=self.spec.phases,
                fields={"abort_reason": None, "finished_at": None, "waiting_for_user": False},
            )
            if found is None:
                warn = update_latest_link(self.run_dir.parent, self.run_dir, "delegate")
                if warn:
                    self.log(warn)
        return out

    def start_reviewers(self) -> dict:
        raise RunnerError("start-reviewers is not supported for delegate runs")

    def start_fixer(self) -> dict:
        raise RunnerError("start-fixer is not supported for delegate runs")

    def collect(self) -> dict:
        raise RunnerError("collect is not supported for delegate runs")

    def autodecide(self) -> dict:
        raise RunnerError("autodecide is not supported for delegate runs")
