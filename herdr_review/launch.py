"""herdr-review launch: preflight, run directory, orchestrator tab and agent."""
from __future__ import annotations

import hashlib
import json
import random
import re
import shlex
import shutil
import string
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from . import PROMPTS_DIR, __version__, agy, exclusive, gitutil
from .config import LAUNCH_ENV_PREFIX, Config, is_secretish
from .dialogs import MCP_UNCHECKED, mcp_check, resolve_startup_dialog
from .kinds import OPENCODE_CONFIG_NAME, left_out_add_dirs, opencode_config, startup_args, startup_env
from .herdr import Herdr, HerdrResult
from .render import render_file
from .scope import ScopeError, exclusive_rules, fixer_skeleton, kind_rules, orchestrator_scope, resolve_scope, reviewer_steps, untracked_line
from .status import RunStatus

RUN_ID_ALPHABET = string.ascii_lowercase + string.digits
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
    focus: bool = False


def new_run_id(rng: random.Random | None = None) -> str:
    rng = rng or random.SystemRandom()
    return "hr" + "".join(rng.choice(RUN_ID_ALPHABET) for _ in range(4))


def basename_slug(repo: Path) -> str:
    """The readable half of a project directory name."""
    return re.sub(r"[^a-z0-9_-]", "-", Path(repo).name.lower()) or "repo"


def project_slug(repo: Path) -> str:
    """Readable, but unique per repository path: two checkouts named `app` must not share a run
    directory or a `latest` symlink."""
    digest = hashlib.sha256(str(Path(repo).resolve()).encode("utf-8")).hexdigest()[:6]
    return f"{basename_slug(repo)}-{digest}"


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


def _reviewers_table(reviewers: list[dict], run_dir: Path) -> str:
    return "\n".join(
        f"  - `{rv['name']}` — profile `{rv['profile']}` ({rv['kind']}); prompt `{run_dir}/prompts/{rv['profile']}.md`; "
        f"result `{run_dir}/reviews/{rv['profile']}.md`; scratch `{run_dir}/scratch/{rv['profile']}/`"
        for rv in reviewers
    )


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
    found = []
    if not project_dir.is_dir():
        return found
    for d in sorted(project_dir.iterdir()):
        st = d / "status.json"
        if d.is_symlink() or not st.exists():
            continue
        try:
            phase = json.loads(st.read_text(encoding="utf-8")).get("phase")
        except (OSError, json.JSONDecodeError):
            continue
        if phase not in ("finished", "aborted"):
            found.append(f"{d.name} ({phase})")
    return found


def _profile_spec(cfg: Config, profile: str, name: str, runs_dir: Path, agent_dir: Path) -> dict:
    p = cfg.profiles[profile]
    return {"name": name, "profile": profile, "kind": p.kind, "args": startup_args(p.kind, p.args, runs_dir, agent_dir), "env_keys": sorted(p.env)}


def _refuse_into_dialog(orch: dict, profile: str, tab_id: str, run_dir: Path, retry: bool = False) -> None:
    """herdr does not recognise agy's file dialog and would type the prompt into it: the sensor's state tells. Before
    the <retry> of a stalled prompt, the first one reached agy, which may be at work on it."""
    if orch["kind"] != "agy" or not agy.confirms(agy.read_state(run_dir, orch["name"])):
        return
    if retry:
        what = (f"the first prompt stalled and agy now waits for a confirmation in tab {tab_id}; no second prompt was "
                f"sent. Check the tab, close it with `herdr-review close {run_dir}`, then launch again.")
    else:
        what = (f"it waits for a confirmation in tab {tab_id}; no prompt was sent. Check the tab, close it with "
                f"`herdr-review close {run_dir}`, then launch again.")
    raise LaunchError(f"orchestrator '{profile}': {what}\nRun directory: {run_dir}")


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

    # ----- preflight
    if environ.get("HERDR_ENV") != "1":
        raise LaunchError("not inside herdr: HERDR_ENV is not 1")
    workspace_id = environ.get("HERDR_WORKSPACE_ID")
    if not workspace_id:
        raise LaunchError("HERDR_WORKSPACE_ID is not set; run from a herdr-managed pane")
    if not herdr.status_ok():
        raise LaunchError("herdr server is not running (check `herdr status`)")
    try:
        repo = gitutil.repo_root(cwd)
    except gitutil.GitError as e:
        raise LaunchError(str(e)) from e
    reviewers, orch_profile, fixer_profile = resolve_selection(cfg, opts)
    if not Path(runner_path).is_file():
        raise LaunchError(f"runner not found: {runner_path}")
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
    for pname in dict.fromkeys([*usable, orch_profile, fixer_profile]):
        if cfg.profiles[pname].kind == "agy":
            # Its own --settings is merged into the session settings of its agents: check it before anything is made.
            try:
                agy.load_settings(agy.split_settings(cfg.profiles[pname].args)[0], repo, home)
            except agy.AgyError as e:
                raise LaunchError(f"profile '{pname}': {e}") from e
    try:
        base = opts.base or gitutil.detect_base(repo)
        mb = gitutil.merge_base(repo, base)
        head = gitutil.head_commit(repo)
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
    for stale in _unfinished_runs(project_dir):
        warnings.append(f"another run of this repository is not finished: {stale}")

    # ----- run directory
    run_id = run_id or new_run_id()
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
        reviewers_spec = [_profile_spec(cfg, p, f"{run_id}-{p}", runs_dir, repo) for p in usable]
        orch = _profile_spec(cfg, orch_profile, f"{run_id}-orch", runs_dir, repo)
        fixer = _profile_spec(cfg, fixer_profile, f"{run_id}-fixer", runs_dir, repo)
        for spec in (*reviewers_spec, orch, fixer):
            if spec["kind"] == "agy":
                # The fixer too: the runner starts it later with the args of run.json.
                spec["args"] = agy.prepare(run_dir, repo, runner_path, spec["name"], cfg.profiles[spec["profile"]].args, home,
                                           orchestrator=spec is orch)
        description = (opts.description or "").strip() or "(not provided)"
        plan_ref = plan_reference(opts.plan, repo, cwd, run_dir)
        branch = gitutil.current_branch(repo)
        run_json = {
            "version": __version__,
            "run_id": run_id,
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
        if any(spec["kind"] == "opencode" for spec in (*reviewers_spec, orch, fixer)):
            # Every opencode agent of the run reads it through OPENCODE_CONFIG (kinds.startup_env), the fixer too,
            # which the runner starts later.
            (run_dir / OPENCODE_CONFIG_NAME).write_text(json.dumps(opencode_config(run_dir), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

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
            "RUNNER": str(runner_path),
            "RUN_ID": run_id,
            "REPO": str(repo),
            "BRANCH": branch,
            "BASE_REF": base,
            "MERGE_BASE": mb,
            "START_HEAD": head,
            "SCOPE": orchestrator_scope(scope, mb),
            "UNCOMMITTED_COUNT": len(uncommitted),
            "REVIEWERS": _reviewers_table(reviewers_spec, run_dir),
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
        })
        (run_dir / "orchestrator.md").write_text(orch_text, encoding="utf-8")
        status = RunStatus.create(run_dir, run_id=run_id, repo=str(repo), branch=branch, base=base, merge_base=mb, autodecide=autodecide, layout=layout)
    except OSError as e:
        raise LaunchError(f"cannot write the run directory {run_dir}: {e}") from e
    except agy.AgyError as e:       # the profile's --settings file changed since the preflight
        raise LaunchError(f"agy settings: {e}\nRun directory: {run_dir}") from e

    # ----- herdr: log into runner.log from here on, mask profile secrets
    log_path = run_dir / "runner.log"

    def log(line: str) -> None:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} launch: {line}\n")

    log(f"run {run_id} created in {run_dir}; reviewers: {', '.join(usable)}")
    herdr.log = log
    secrets = [v for p in cfg.profiles.values() for k, v in p.env.items() if is_secretish(k, v)]
    for name in cfg.env_var_refs:
        raw = environ.get(name)
        if raw and is_secretish(name, raw):     # the same secrets before ${VAR} expansion
            secrets.append(raw)
    herdr.mask_values = secrets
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
    env_all.update(startup_env(orch["kind"], run_dir))
    env_all.update(cfg.profiles[orch_profile].env)
    # The runner expands the profiles' ${VAR} again, in this tab (config.launch_environ): a variable that this tab
    # sets to a value of its own keeps its launch value under LAUNCH_ENV_PREFIX.
    for name in refs:
        if name in environ and env_all[name] != environ[name]:
            env_all[LAUNCH_ENV_PREFIX + name] = environ[name]
    env_all[exclusive.AGENT_ENV] = orch["name"]
    try:
        r = herdr.tab_create(workspace_id, str(repo), f"rv-{run_id}: orch", env_all, focus=False)
        if not r.ok or not r.result:
            raise LaunchError(f"herdr tab create failed: {r.error_code}: {r.message}\nRun directory: {run_dir}")
        try:
            tab_id = r.result["tab"]["tab_id"]
            pane_id = r.result["root_pane"]["pane_id"]
        except (KeyError, TypeError) as e:
            raise LaunchError(f"unexpected `tab create` response: {r.text[:300]}\nRun directory: {run_dir}") from e
        status.set("orchestrator", {"name": orch["name"], "profile": orch_profile, "kind": orch["kind"], "tab": tab_id, "pane": pane_id})
        status.save()

        r = herdr.agent_start(orch["name"], orch["kind"], pane_id, orch["args"])
        refusal = None
        if r.ok:
            # herdr 0.9.0 takes Claude Code's MCP dialog with several servers for an idle agent:
            # look before the prompt is typed into it. A screen herdr could not read stops the launch too.
            outcome = mcp_check(herdr, orch["name"])
            if not outcome.resolved:
                refusal = outcome.refusal or MCP_UNCHECKED
        elif r.error_code == "agent_not_ready":
            outcome = resolve_startup_dialog(herdr, orch["name"])
            if outcome.resolved:
                log("orchestrator startup dialog resolved automatically")
                r = HerdrResult(True, 0)
            refusal = outcome.refusal
        if refusal:
            raise LaunchError(
                f"orchestrator '{orch_profile}' failed to start: {refusal}\n"
                f"Tab {tab_id} is left open for inspection.\n"
                f"Run directory: {run_dir}"
            )
        if not r.ok:
            screen = herdr.pane_read(pane_id) or ""
            raise LaunchError(
                f"orchestrator '{orch_profile}' failed to start: {r.error_code}: {r.message}\n"
                f"Tab {tab_id} is left open for inspection. Last screen:\n{screen[-2000:]}\n"
                f"Run directory: {run_dir}"
            )
        text = render_file(PROMPTS_DIR / "terminal.md", {"FILE": str(run_dir / "orchestrator.md")}).strip() + TERMINAL_EXTRA_ORCH
        _refuse_into_dialog(orch, orch_profile, tab_id, run_dir)
        r = herdr.agent_prompt(orch["name"], text, until="working", timeout_ms=ORCH_PROMPT_TIMEOUT_MS)
        if not r.ok and r.error_code in ("agent_prompt_stalled", "timeout"):
            log("orchestrator prompt stalled, retrying once")
            _refuse_into_dialog(orch, orch_profile, tab_id, run_dir, retry=True)
            r = herdr.agent_prompt(orch["name"], text, until="working", timeout_ms=ORCH_PROMPT_TIMEOUT_MS)
        if not r.ok and orch["kind"] == "agy":
            # agy may be at work on the prompt, or wait on a dialog herdr does not see, which a prompt sent by command
            # could approve: the message prints no such command.
            raise LaunchError(
                f"orchestrator did not start working: {r.error_code}: {r.message}\n"
                f"agy may already be working on the prompt, or wait for a confirmation that herdr does not see, in tab "
                f"{tab_id}: check the tab and answer any dialog there yourself. Only if agy sits idle with no dialog, "
                f"type this prompt into it by hand:\n  {text}\n"
                f"A prompt sent by command could approve a dialog. Or close the run with "
                f"`herdr-review close {run_dir}` and launch again.\n"
                f"Run directory: {run_dir}"
            )
        if not r.ok:
            raise LaunchError(
                f"orchestrator did not start working: {r.error_code}: {r.message}\n"
                f"Re-prompt by hand:\n  herdr agent prompt {orch['name']} \"{text}\"\n"
                f"Run directory: {run_dir}"
            )
    except LaunchError as e:
        # The directory stays for inspection, but the run must not be reported as unfinished forever.
        status.set("abort_reason", str(e))
        status.set_phase("aborted")
        raise
    latest = project_dir / "latest"
    try:
        if latest.is_symlink() or latest.exists():
            latest.unlink()
        latest.symlink_to(run_dir.name)
    except OSError as e:
        warnings.append(f"cannot update {latest}: {e}")
        log(f"cannot update {latest}: {e}")
    status.set_phase("reviewing")
    if opts.focus:
        herdr.tab_focus(tab_id)
    return {
        "run_id": run_id,
        "run_dir": str(run_dir),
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
        "hints": {"focus": f"herdr agent focus {orch['name']}", "status": f"{runner_path} status latest"},
    }
