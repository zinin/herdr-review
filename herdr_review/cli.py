"""Command-line interface for herdr-review."""
from __future__ import annotations

import argparse
import copy
import json
import math
import os
import sys
from pathlib import Path
from typing import Callable, Mapping

from . import RUNNER_PATH, __version__, agy, exclusive, gitutil
from .config import SCOPES, ConfigError, load_config, public_json
from .delegate import SKILL_FOR_MODE, DelegateError, DelegateOptions, DelegateWorkflow, launch_delegate
from .design_review import DesignReviewError, DesignReviewOptions, DesignReviewWorkflow, prepare_design_review
from .herdr import Herdr
from .launch import LaunchError, LaunchOptions, launch
from .pool import AgentPool
from .render import RenderError
from .report import (
    build_report_index,
    format_ambiguous_error,
    format_artifact_text,
    format_default_text,
    format_reviews_text,
    read_artifact,
    read_reviews,
    select_any_candidate,
)
from .runner import Runner, RunnerError
from .scope import uncommitted_counts
from .session import (
    RUN_KINDS,
    SessionError,
    basename_slug,
    matches_herdr_session,
    project_slug,
    resolve_workspace,
    spec_for,
)
from .status import RunStatus, StatusError

EXCLUSIVE_USAGE = "herdr-review exclusive [--wait SEC] [--timeout SEC] -- COMMAND [ARG...]"
_ANY_REPORT_KINDS: tuple[str, ...] = ("review", "delegate")


def seconds(zero_ok: bool) -> Callable[[str], float]:
    """An argparse type: a finite number of seconds, 0 allowed only when <zero_ok>."""
    def parse(text: str) -> float:
        try:
            value = float(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"not a number of seconds: {text!r}") from None
        if not math.isfinite(value) or value < 0 or (value == 0 and not zero_ok):
            raise argparse.ArgumentTypeError(f"must be {'0 or more' if zero_ok else 'more than 0'} seconds, not {text!r}")
        return value
    return parse


def poll_sec_from(environ: Mapping[str, str], default: float) -> float:
    """HERDR_REVIEW_POLL_SEC, the tests' knob for every polling loop; <default> without it."""
    raw = environ.get("HERDR_REVIEW_POLL_SEC")
    if raw is None:
        return default
    try:
        poll = float(raw)
    except ValueError:
        raise RunnerError(f"HERDR_REVIEW_POLL_SEC={raw!r} is not a number") from None
    if not poll > 0:
        raise RunnerError(f"HERDR_REVIEW_POLL_SEC={raw!r} must be a positive number")
    return poll


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="herdr-review", description="Multi-agent code review inside herdr")
    parser.add_argument("--version", action="version", version=f"herdr-review {__version__}")
    sub = parser.add_subparsers(dest="cmd")

    p = sub.add_parser("profiles", help="print the validated config (profiles without secrets)")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("launch", help="start a review run: orchestrator tab + agent")
    p.add_argument("--preset")
    p.add_argument("--reviewers", help="comma-separated profile names")
    p.add_argument("--orchestrator")
    p.add_argument("--fixer")
    p.add_argument("--base", help="base branch or ref (default: origin/HEAD, master, main)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--autodecide", dest="autodecide", action="store_true", default=None)
    g.add_argument("--no-autodecide", dest="autodecide", action="store_false")
    p.add_argument("--layout", choices=("tabs", "grid"))
    p.add_argument("--description", help="what was implemented (goes into the review prompt)")
    p.add_argument("--plan", help="the plan / requirements: a file path or free text (goes into the review prompt)")
    p.add_argument("--scope", choices=SCOPES,
                   help="the change under review: auto (the branch's commits, else the working tree), commits, worktree")
    p.add_argument("--title", help="short semantic tab title (optional)")
    p.add_argument("--focus", action="store_true", help="switch to the orchestrator tab")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("design-review", help="prepare a parallel design/plan review run")
    p.add_argument("--preset")
    p.add_argument("--reviewers", help="comma-separated profile names")
    p.add_argument("--design", help="path to design document")
    p.add_argument("--plan", help="path to implementation plan")
    p.add_argument("--draft-file", help="path to draft document")
    p.add_argument("--context-file", help="path to session context document")
    ng = p.add_mutually_exclusive_group()
    ng.add_argument("--notes", help="reviewer focus / notes text")
    ng.add_argument("--notes-file", help="path to reviewer focus / notes file")
    ag = p.add_mutually_exclusive_group()
    ag.add_argument("--autodecide", dest="autodecide", action="store_true", default=None)
    ag.add_argument("--no-autodecide", dest="autodecide", action="store_false")
    p.add_argument("--title", help="short semantic tab title (optional)")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("delegate", help="delegate plan execution to an interactive herdr tab")
    p.add_argument("--profile", required=True, help="agent profile name")
    p.add_argument("--mode", required=True, choices=tuple(SKILL_FOR_MODE), help="execution mode (subagent or native)")
    p.add_argument("--plan", required=True, help="path to implementation plan")
    p.add_argument("--design", help="path to design document")
    p.add_argument("--context-file", help="path to session context document")
    ig = p.add_mutually_exclusive_group()
    ig.add_argument("--instructions", help="additional instructions text")
    ig.add_argument("--instructions-file", help="path to additional instructions file")
    p.add_argument("--title", help="short semantic tab title (optional)")
    p.add_argument("--focus", action="store_true", help="switch to the delegate tab")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("status", help="show a run's status")
    p.add_argument("run_pos", nargs="?", metavar="DIR", help="run directory or 'latest'")
    p.add_argument("--run", help="run directory or 'latest' (default: $HERDR_REVIEW_RUN, else latest)")
    p.add_argument("--kind", choices=tuple(RUN_KINDS), help="run kind when resolving latest")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("report", help="show a run's report, metadata index, or individual artifacts")
    p.add_argument("run_pos", nargs="?", metavar="DIR", help="run directory or 'latest'")
    p.add_argument("--run", help="run directory or 'latest' (default: $HERDR_REVIEW_RUN, else latest)")
    p.add_argument(
        "--kind",
        choices=(*RUN_KINDS, "any"),
        help="run kind when resolving latest ('any' searches review and delegate)",
    )
    rg = p.add_mutually_exclusive_group()
    rg.add_argument(
        "--artifact",
        metavar="NAME",
        help=(
            "artifact to print: report, issues, decisions, handoff, plan, design, context, instructions, "
            "fix-reports, fix-report:<id>, fix-tasks, fix-task:<id>"
        ),
    )
    rg.add_argument("--review", action="append", metavar="PROFILE", help="reviewer profile to print (repeatable)")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("close", help="close every tab and pane of a finished run")
    p.add_argument("run_pos", nargs="?", metavar="DIR", help="run directory or 'latest'")
    p.add_argument("--run", help="run directory or 'latest' (default: $HERDR_REVIEW_RUN, else latest)")
    p.add_argument("--kind", choices=tuple(RUN_KINDS), help="run kind when resolving latest")
    p.add_argument("--force", action="store_true", help="close a run that is still in progress")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("exclusive", help="run a heavy command (a build, tests, an install, a server) only while no other runs on this machine")
    p.add_argument("--wait", type=seconds(zero_ok=True), default=exclusive.DEFAULT_WAIT_SEC, metavar="SEC",
                   help="how long to wait for a turn before exiting 75 (default 60; 0 tries once)")
    p.add_argument("--timeout", type=seconds(zero_ok=False), default=exclusive.DEFAULT_TIMEOUT_SEC, metavar="SEC",
                   help="stop the command, with every process under it, after this many seconds and exit 124 (default 1800)")
    p.add_argument("command", nargs=argparse.REMAINDER, help="the command and its arguments, after --")

    r = sub.add_parser("run", help="runner subcommands used by the orchestrator agent")
    rs = r.add_subparsers(dest="subcmd", required=True)

    def runsub(name: str, help_: str) -> argparse.ArgumentParser:
        sp = rs.add_parser(name, help=help_)
        sp.add_argument("--run", help="run directory (default: $HERDR_REVIEW_RUN)")
        return sp

    runsub("start-reviewers", "create tabs/panes and start every reviewer")
    sp = runsub("wait", "wait for a state change, a blocked agent, or the check-in interval")
    sp.add_argument("--agent")
    sp.add_argument("--checkin", type=seconds(zero_ok=False), metavar="SEC",
                    help="override check-in interval in seconds (must be > 0)")
    sp = runsub("prompt", "send an agent its prompt (its review prompt, or --file)")
    sp.add_argument("name")
    sp.add_argument("--file")
    sp.add_argument("--retry", action="store_true")
    sp = runsub("fail", "take an agent out of the run")
    sp.add_argument("name")
    sp.add_argument("--reason", required=True)
    runsub("autodecide", "switch the run to automatic decisions (one-way)")
    runsub("collect", "validate review files, re-prompt once, detect drift")
    runsub("reviews", "return collected review files as JSON (design-review)")
    runsub("caller", "return caller.md prompt as JSON (design-review)")
    runsub("start-fixer", "create the fixer's tab/pane and start it")
    sp = runsub("notify", "show a herdr notification")
    sp.add_argument("--title", required=True)
    sp.add_argument("--body")
    sp.add_argument("--sound", choices=("none", "done", "request"))
    sp = runsub("phase", "record the current phase")
    sp.add_argument("name")
    sp = runsub("finish", "mark the run finished")
    sp.add_argument("--commits", default="", help="comma-separated commit hashes")
    sp.add_argument("--report-file", help="path to report markdown to copy into run_dir/report.md (design-review)")
    return parser


def status_run_spec(args: argparse.Namespace) -> str | None:
    flag = getattr(args, "run", None)
    positional = getattr(args, "run_pos", None)
    if flag is not None and positional is not None and flag != positional:
        raise RunnerError("pass the run either positionally or with --run, not both")
    return flag if flag is not None else positional


def recorded_repo(run_dir: Path) -> str | None:
    """The repository a run belongs to, as its own status.json records it."""
    try:
        data = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    repo = data.get("repo") if isinstance(data, dict) else None
    return repo if isinstance(repo, str) and repo else None


def resolve_latest(latest: Path, repo: Path) -> Path:
    """Follow a `latest` symlink, refusing a run that belongs to another repository."""
    run_dir = latest.resolve()
    recorded = recorded_repo(run_dir)
    if recorded is not None and Path(recorded) != Path(repo):
        raise RunnerError(f"{latest} points at a run of {recorded}, not {repo}")
    return run_dir


def _read_run_json(run_dir: Path) -> dict | None:
    try:
        data = json.loads((Path(run_dir) / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read_status_json(run_dir: Path) -> dict | None:
    try:
        data = json.loads((Path(run_dir) / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _run_kind_from_data(data: Mapping | None) -> str:
    if data is None:
        return "review"
    try:
        return spec_for(data).kind
    except SessionError as e:
        raise RunnerError(str(e)) from e


def _run_kind_of(run_dir: Path) -> str:
    """Read run_kind from run.json; missing or unreadable run.json defaults to 'review'."""
    return _run_kind_from_data(_read_run_json(run_dir))


def _env_run_kind(run_dir: Path) -> str | None:
    """Inspect a HERDR_REVIEW_RUN directory's run_kind when --kind is passed explicitly."""
    data = _read_run_json(run_dir)
    if data is None:
        data = _read_status_json(run_dir)
    if data is None:
        return None
    raw = data.get("run_kind")
    candidate = "review" if raw is None else raw
    return candidate if isinstance(candidate, str) and candidate in RUN_KINDS else None


def workflow_for(run_dir: Path, poll_sec: float = 5.0) -> AgentPool:
    """Instantiate the workflow facade for <run_dir>; missing/unreadable run.json defaults to Runner."""
    kind = _run_kind_of(run_dir)
    if kind == "design-review":
        return DesignReviewWorkflow(run_dir, poll_sec=poll_sec)
    if kind == "delegate":
        return DelegateWorkflow(run_dir, poll_sec=poll_sec)
    return Runner(run_dir, poll_sec=poll_sec)


def resolve_status_run_dir(
    arg: str | None,
    environ: Mapping[str, str],
    cwd: Path,
    *,
    kind: str | None = None,
) -> Path:
    if kind is not None:
        try:
            spec = spec_for(kind)
        except SessionError as e:
            raise RunnerError(str(e)) from e
    else:
        spec = spec_for("review")
    if arg and arg != "latest":
        path = Path(arg).expanduser()
        if kind is not None:
            data = _read_run_json(path)
            if data is not None:
                actual = _run_kind_from_data(data)
                if actual != kind:
                    raise RunnerError(f"{path} is a {actual} run, not {kind}")
        return path
    if not arg and environ.get("HERDR_REVIEW_RUN"):
        env_dir = Path(environ["HERDR_REVIEW_RUN"])
        if kind is None or _env_run_kind(env_dir) == kind:
            return env_dir
    try:
        cfg = load_config(environ=environ)
        workdir, _ = resolve_workspace(cwd, require_git=False, allow_unsafe_root=True, environ=environ)
    except (ConfigError, SessionError) as e:
        raise RunnerError(str(e)) from e
    runs_dir = (Path(cwd) / cfg.settings.runs_dir).resolve()
    latest = runs_dir / project_slug(workdir) / spec.latest_name
    if latest.exists():
        return resolve_latest(latest, workdir)
    # Runs made before project directories carried the path digest live under the bare basename.
    if spec.kind == "review":
        legacy = runs_dir / basename_slug(workdir) / spec.latest_name
        if legacy.exists():
            recorded = recorded_repo(legacy.resolve())
            if recorded is not None and Path(recorded) == Path(workdir):
                return resolve_latest(legacy, workdir)
    if kind is not None:
        raise RunnerError(f"no runs of kind {spec.kind} for this workspace under {latest.parent}")
    raise RunnerError(f"no runs for this repository under {latest.parent}")


def _probe_latest_candidate(
    runs_dir: Path,
    workdir: Path,
    kind: str,
) -> tuple[Path, RunStatus, dict | None] | None:
    spec = spec_for(kind)
    links: list[tuple[Path, bool]] = [(runs_dir / project_slug(workdir) / spec.latest_name, False)]
    if kind == "review":
        legacy = runs_dir / basename_slug(workdir) / spec.latest_name
        if legacy != links[0][0]:
            links.append((legacy, True))
    for link, is_legacy in links:
        try:
            if not link.exists():
                continue
            run_dir = link.resolve()
            if not run_dir.is_dir():
                continue
        except (OSError, RuntimeError):
            continue
        try:
            st = RunStatus.load(run_dir)
        except (StatusError, OSError, ValueError):
            continue
        raw_repo = st.data.get("repo")
        recorded = raw_repo if isinstance(raw_repo, str) and raw_repo else None
        if is_legacy:
            if recorded is None or Path(recorded) != Path(workdir):
                continue
        elif recorded is not None and Path(recorded) != Path(workdir):
            continue
        run_json = _read_run_json(run_dir)
        try:
            actual_kind = _run_kind_from_data(run_json if run_json is not None else st.data)
        except RunnerError:
            continue
        if actual_kind != kind:
            continue
        return run_dir, st, run_json
    return None


def resolve_any_report_run(
    arg: str | None,
    environ: Mapping[str, str],
    cwd: Path,
) -> tuple[Path | None, list[dict]]:
    if arg and arg != "latest":
        path = Path(arg).expanduser()
        data = _read_run_json(path)
        actual = _run_kind_from_data(data if data is not None else _read_status_json(path))
        if actual not in _ANY_REPORT_KINDS:
            raise RunnerError(f"{path} is a {actual} run, not review or delegate")
        return path, []
    if not arg and environ.get("HERDR_REVIEW_RUN"):
        env_dir = Path(environ["HERDR_REVIEW_RUN"]).expanduser()
        if _env_run_kind(env_dir) in _ANY_REPORT_KINDS:
            return env_dir, []
    try:
        cfg = load_config(environ=environ)
        workdir, _ = resolve_workspace(cwd, require_git=False, allow_unsafe_root=True, environ=environ)
    except (ConfigError, SessionError) as e:
        raise RunnerError(str(e)) from e
    runs_dir = (Path(cwd) / cfg.settings.runs_dir).resolve()
    project_dir = runs_dir / project_slug(workdir)
    candidates: list[tuple[Path, RunStatus, dict | None]] = []
    for kind in _ANY_REPORT_KINDS:
        found = _probe_latest_candidate(runs_dir, workdir, kind)
        if found is not None:
            candidates.append(found)
    if not candidates:
        raise RunnerError(f"no review or delegate runs for this workspace under {project_dir}")
    if len(candidates) == 1:
        return candidates[0][0], []
    return select_any_candidate(candidates)


def _run_dir_arg(args: argparse.Namespace, environ: Mapping[str, str]) -> Path:
    value = getattr(args, "run", None) or environ.get("HERDR_REVIEW_RUN")
    if not value:
        raise RunnerError("no run directory: pass --run DIR or set HERDR_REVIEW_RUN")
    return Path(value).expanduser()


def cmd_profiles(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    pub = public_json(load_config(environ=environ))
    if args.json:
        print(json.dumps(pub, ensure_ascii=False, indent=2))
        return 0
    print(f"config: {pub['config_path']}")
    print("profiles:")
    for name, p in pub["profiles"].items():
        env = f" env={','.join(p['env_keys'])}" if p["env_keys"] else ""
        print(f"  {name:<26} {p['kind']:<10} {' '.join(p['args'])}{env}")
    print("presets:")
    for name, p in pub["presets"].items():
        print(f"  {name:<12} reviewers={','.join(p['reviewers'])} orchestrator={p['orchestrator']} fixer={p['fixer']}")
    print("settings: " + " ".join(f"{k}={v}" for k, v in pub["settings"].items()))
    for w in pub["warnings"]:
        print(f"warning: {w}", file=sys.stderr)
    return 0


def scope_lines(result: dict) -> list[str]:
    """The launch summary's lines about what the reviewers review."""
    if result["scope"] == "commits":
        lines = [f"  объём:        коммиты ветки ({result['base']}..HEAD)"]
        if result["uncommitted"]:
            changed, untracked = uncommitted_counts(result["uncommitted"])
            lines.append(f"  вне ревью:    ваши незакоммиченные файлы (изменённых: {changed}, неотслеживаемых: {untracked}); их никто не удалит и не закоммитит")
        return lines
    line = "  объём:        рабочее дерево — коммиты и незакоммиченное"
    untracked = result.get("untracked") or {}
    if untracked.get("files"):
        line += f"; неотслеживаемых файлов у ревьюеров: {untracked['files']}"
        if untracked.get("skipped"):
            line += f", из них пропущено: {untracked['skipped']}"
    # The fixer commits nothing in this scope: the change under review is uncommitted work.
    return [line, "  фиксы:        останутся незакоммиченными — закоммитите их сами"]


def _agy_poll_sec_from(environ: Mapping[str, str]) -> float | None:
    if "HERDR_REVIEW_POLL_SEC" not in environ:
        return None
    return min(poll_sec_from(environ, agy.READY_POLL_SEC), agy.READY_POLL_SEC)


def cmd_launch(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    cfg = load_config(environ=environ)
    reviewers = [x.strip() for x in args.reviewers.split(",") if x.strip()] if args.reviewers else None
    opts = LaunchOptions(
        preset=args.preset, reviewers=reviewers, orchestrator=args.orchestrator, fixer=args.fixer, base=args.base,
        autodecide=args.autodecide, layout=args.layout, description=args.description, plan=args.plan, focus=args.focus,
        scope=args.scope, title=args.title,
    )
    result = launch(opts, cfg, Herdr(), environ, Path.cwd(), RUNNER_PATH, agy_poll_sec=_agy_poll_sec_from(environ))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print(f"Запущен прогон {result['run_id']}")
    print(f"  run dir:      {result['run_dir']}")
    tab_desc = f"вкладка {result['tab']} «{result['tab_label']}»" if result.get("tab_label") else f"вкладка {result['tab']}"
    print(f"  оркестратор:  {result['orchestrator']} ({tab_desc})")
    print(f"  ревьюеры:     {', '.join(result['reviewers'])}")
    if result["skipped"]:
        print(f"  пропущены:    {', '.join(result['skipped'])}")
    print(f"  база:         {result['base']} ({result['merge_base'][:12]})")
    for line in scope_lines(result):
        print(line)
    print(f"  autodecide:   {'on' if result['autodecide'] else 'off'}; layout: {result['layout']}")
    print(f"  смотреть:     {result['hints']['focus']}")
    print(f"  статус:       {result['hints']['status']}")
    for w in result["warnings"]:
        print(f"warning: {w}", file=sys.stderr)
    return 0


def cmd_design_review(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    cfg = load_config(environ=environ)
    reviewers = [x.strip() for x in args.reviewers.split(",") if x.strip()] if args.reviewers else None
    opts = DesignReviewOptions(
        preset=args.preset,
        reviewers=reviewers,
        design=args.design,
        plan=args.plan,
        draft_file=args.draft_file,
        context_file=args.context_file,
        notes=args.notes,
        notes_file=args.notes_file,
        autodecide=args.autodecide,
        title=args.title,
    )
    result = prepare_design_review(opts, cfg, Herdr(), environ, Path.cwd(), RUNNER_PATH)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print(f"Подготовлено дизайн-ревью {result['run_id']}")
    print(f"  run dir:      {result['run_dir']}")
    where = f" (branch: {result['branch']})" if result.get("branch") else (" (git)" if result.get("is_git") else " (не git)")
    print(f"  workdir:      {result['workdir']}{where}")
    print(f"  ревьюеры:     {', '.join(result['reviewers'])}")
    if result["skipped"]:
        print(f"  пропущены:    {', '.join(result['skipped'])}")
    print(f"  autodecide:   {'on' if result['autodecide'] else 'off'}; layout: {result['layout']}")
    print(f"  инструкция:   {result['caller_prompt']}")
    print(f"  запуск:       {result['hints']['start']}")
    print(f"  статус:       {result['hints']['status']}")
    for w in result["warnings"]:
        print(f"warning: {w}", file=sys.stderr)
    return 0


def cmd_delegate(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    cfg = load_config(environ=environ)
    opts = DelegateOptions(
        profile=args.profile,
        mode=args.mode,
        plan=args.plan,
        design=args.design,
        context_file=args.context_file,
        instructions=args.instructions,
        instructions_file=args.instructions_file,
        title=args.title,
        focus=args.focus,
    )
    result = launch_delegate(
        opts, cfg, Herdr(), environ, Path.cwd(), RUNNER_PATH, agy_poll_sec=_agy_poll_sec_from(environ),
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print(f"Запущено делегирование {result['run_id']}")
    print(f"  run dir:      {result['run_dir']}")
    tab_desc = f"вкладка {result['tab']} «{result['tab_label']}»" if result.get("tab_label") else f"вкладка {result['tab']}"
    print(f"  агент:        {result['profile']} ({result['agent']}, {tab_desc})")
    print(f"  режим:        {result['mode']} ({result['skill']})")
    phase = result.get("phase")
    if phase and phase != "delegated":
        print(f"  фаза:         {phase} (агент уже завершил прогон)")
    where = f" (branch: {result['branch']})" if result.get("branch") else (" (git)" if result.get("is_git") else " (не git)")
    print(f"  workdir:      {result['workdir']}{where}")
    print(f"  смотреть:     {result['hints']['focus']}")
    print(f"  статус:       {result['hints']['status']}")
    print(f"  закрыть:      {result['hints']['close']}")
    for w in result["warnings"]:
        print(f"warning: {w}", file=sys.stderr)
    return 0


def queue_line(state: Mapping) -> str:
    """The machine's build queue, in `status` text."""
    held = state.get("held")
    if held is None:
        return f"очередь сборок: не удалось проверить ({state.get('error')})"
    if not held:
        return "очередь сборок: свободна"
    pid = state.get("pid")
    if pid is None:
        return "очередь сборок: занята — процессом, который себя не назвал"
    if state.get("run_id"):
        name = state.get("agent") or f"pid {pid}"
        raw_title = state.get("tab_title")
        title_part = f" · {raw_title.strip()}" if isinstance(raw_title, str) and raw_title.strip() else ""
        who = f"{name} (прогон {state['run_id']}{title_part})"
    else:
        who = f"pid {pid} вне ревью"
    line = f"очередь сборок: занята — {who}: {state.get('command')}"
    since = state.get("since_sec")
    if since is not None:
        line += f", {since} с" if since < 60 else f", {since // 60} мин"
    return line


def queue_stop_line(stopped: exclusive.Stopped) -> str:
    """The command of its run that `close` stopped in the build queue, or that still ran after the stop's wait."""
    if stopped.still_running_after is None:
        return f"остановлена команда из очереди сборок: {stopped.what}"
    return (f"команда из очереди сборок не остановилась за {stopped.still_running_after:.0f} с после SIGTERM: "
            f"{stopped.what}; её остановит --timeout")


def _status_header(run_kind: str, data: Mapping, run_json: Mapping | None) -> str:
    if run_kind == "design-review":
        header = f"run {data.get('run_id')} (design-review)  phase: {data.get('phase')}  workdir: {data.get('repo')}"
        if data.get("branch"):
            header += f"  branch: {data.get('branch')}"
        return header
    if run_kind == "delegate":
        mode = data.get("mode") or (run_json.get("mode") if run_json else None) or "?"
        header = f"run {data.get('run_id')} (delegate: {mode})  phase: {data.get('phase')}  workdir: {data.get('repo')}"
        if data.get("branch"):
            header += f"  branch: {data.get('branch')}"
        return header
    return f"run {data.get('run_id')}  phase: {data.get('phase')}  branch: {data.get('branch')} → {data.get('base')}"


def _waiting_line(run_kind: str) -> str:
    if run_kind == "design-review":
        return "ожидает ответа пользователя"
    if run_kind == "delegate":
        return "ожидает ответа пользователя во вкладке делегата"
    return "ожидает ответа пользователя в панели оркестратора"


def cmd_status(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    run_dir = resolve_status_run_dir(status_run_spec(args), environ, Path.cwd(), kind=args.kind)
    try:
        st = RunStatus.load(run_dir)
    except StatusError as e:
        raise RunnerError(str(e)) from e
    run_json = _read_run_json(run_dir)
    run_kind = _run_kind_from_data(run_json if run_json is not None else st.data)
    data = copy.deepcopy(st.data)
    live_changed: set[str] = set()
    if run_json is not None and run_kind == "delegate" and data.get("closed_at") is None and data.get("phase") in ("delegated", "finished"):
        wf = DelegateWorkflow(run_dir, read_only=True, environ=environ)
        for name, agent in data.get("agents", {}).items():
            if agent.get("role") == "delegate":
                view = wf.live_agent_view(name, environ)
                if view:
                    if view["state"] != agent.get("state"):
                        live_changed.add(name)
                    agent["state"] = view["state"]
                    agent["reason"] = view.get("reason")
                    agent["background"] = view.get("background")
    queue = exclusive.queue_state(exclusive.runs_dir_of(run_dir))
    tab_title = None
    for candidate in (data.get("tab_title"), run_json.get("tab_title") if run_json else None):
        if isinstance(candidate, str) and candidate.strip():
            tab_title = candidate.strip()
            break
    if args.json:
        out = copy.deepcopy(data)
        out["run_dir"] = str(run_dir)
        out["run_kind"] = run_kind
        if tab_title:
            out["tab_title"] = tab_title
        elif isinstance(out.get("tab_title"), str) and not out["tab_title"].strip():
            out["tab_title"] = None
        out["exclusive"] = queue
        for n in data.get("agents", {}):
            out["agents"][n]["since_sec"] = None if n in live_changed else st.since_sec(n)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    print(_status_header(run_kind, data, run_json))
    if tab_title:
        print(f"title: {tab_title}")
    print(f"dir: {run_dir}")
    if run_kind != "delegate":
        if data.get("autodecide"):
            when = data.get("autodecide_switched_at")
            print("autodecide: on" + (f" (переключён пользователем: {when})" if when else ""))
        else:
            print("autodecide: off")
    if data.get("waiting_for_user"):
        print(_waiting_line(run_kind))
    if data.get("drift"):
        print("drift: рабочее дерево изменилось во время ревью")
    print(queue_line(queue))
    print(f"{'agent':<28} {'role':<9} {'state':<15} {'since':>6}  file  reason")
    for n, a in data["agents"].items():
        busy = a.get("background") and a["state"] == "working"
        reason = (f"фон: {a['background']}" if busy else a.get("reason") or "")[:60]
        file_ok = "yes" if a.get("result_ok") else "-"
        since = f"{'-':>6}" if n in live_changed else f"{st.since_sec(n):>5}s"
        print(f"{n:<28} {a.get('role', ''):<9} {a['state']:<15} {since}  {file_ok:<4}  {reason}")
    if data.get("commits"):
        print("commits: " + ", ".join(data["commits"]))
    return 0


def cmd_report(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    if args.kind == "any":
        run_dir, candidates = resolve_any_report_run(status_run_spec(args), environ, Path.cwd())
        if run_dir is None:
            if args.json and args.artifact is None and args.review is None:
                print(json.dumps({"ambiguous": True, "candidates": candidates}, ensure_ascii=False, indent=2))
                return 0
            raise RunnerError(format_ambiguous_error(candidates))
    else:
        run_dir = resolve_status_run_dir(status_run_spec(args), environ, Path.cwd(), kind=args.kind)
    try:
        st = RunStatus.load(run_dir)
    except StatusError as e:
        raise RunnerError(str(e)) from e
    run_json = _read_run_json(run_dir)
    _run_kind_from_data(run_json if run_json is not None else st.data)
    if args.artifact is not None:
        payload = read_artifact(run_dir, st, run_json, args.artifact)
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(format_artifact_text(payload), end="")
        return 0
    if args.review is not None:
        payload = read_reviews(run_dir, st, run_json, args.review)
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(format_reviews_text(payload), end="")
        return 0
    if args.json:
        same_session = matches_herdr_session(run_json, environ)
        payload = build_report_index(
            run_dir,
            st,
            run_json,
            caller_tab=environ.get("HERDR_TAB_ID"),
            same_session=same_session,
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(format_default_text(run_dir, st, run_json), end="")
    return 0


def cmd_close(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    run_spec = status_run_spec(args)
    run_dir = resolve_status_run_dir(run_spec, environ, Path.cwd(), kind=args.kind)
    run_kind = _run_kind_of(run_dir)
    if run_kind == "delegate" and args.kind != "delegate" and (not run_spec or run_spec == "latest"):
        raise RunnerError("refusing to close a delegate run implicitly; pass --kind delegate or its run directory")
    result = workflow_for(run_dir).close(force=args.force, environ=environ)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"закрыто: {', '.join(result['closed']) or 'ничего'}")
        if result["already_closed"]:
            print(f"уже закрыты: {', '.join(result['already_closed'])}")
        if result["left_open"]:
            print(f"оставлены открытыми (переименованы вами или уже не принадлежат прогону): {', '.join(result['left_open'])}")
        if result.get("exclusive_stopped"):
            print(queue_stop_line(result["exclusive_stopped"]))
        if result.get("exclusive_stopped_while_closing"):
            print(queue_stop_line(result["exclusive_stopped_while_closing"]))
        for ident, why in result["failed"].items():
            print(f"не удалось закрыть {ident}: {why}", file=sys.stderr)
    return 1 if result["failed"] else 0


def cmd_exclusive(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    command = list(args.command)
    if command[:1] == ["--"]:           # argparse keeps the separator in front of a REMAINDER
        command = command[1:]
    if not command:
        print(f"{exclusive.PREFIX} no command given; usage: {EXCLUSIVE_USAGE}", file=sys.stderr)
        return 2
    try:
        return exclusive.run(command, wait_sec=args.wait, timeout_sec=args.timeout, environ=environ, cwd=Path.cwd(),
                             poll_sec=poll_sec_from(environ, exclusive.POLL_SEC))
    except (exclusive.ExclusiveError, RunnerError, OSError) as e:
        print(f"{exclusive.PREFIX} {e}", file=sys.stderr)
        return 1


def autodecide_now(runner: AgentPool) -> bool:
    """Fresh from disk: a `run wait` can hold its in-memory snapshot for a whole check-in window."""
    try:
        data = json.loads((runner.run_dir / "status.json").read_text(encoding="utf-8"))
        return bool(data.get("autodecide"))
    except (OSError, ValueError, AttributeError):
        return bool(runner.status.data.get("autodecide"))


def cmd_run(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    poll = poll_sec_from(environ, 5.0)
    workflow = workflow_for(_run_dir_arg(args, environ), poll_sec=poll)
    sub = args.subcmd
    if sub == "start-reviewers":
        result = workflow.start_reviewers()
    elif sub == "wait":
        result = workflow.wait(agent=args.agent, checkin_sec=args.checkin)
    elif sub == "prompt":
        result = workflow.prompt(args.name, file=args.file, retry=args.retry)
    elif sub == "fail":
        result = workflow.fail(args.name, args.reason)
    elif sub == "autodecide":
        result = workflow.autodecide()
    elif sub == "collect":
        result = workflow.collect()
    elif sub == "reviews":
        if not isinstance(workflow, DesignReviewWorkflow):
            raise RunnerError(f"run reviews is only supported for design-review runs (got {workflow.run_kind})")
        result = workflow.reviews()
    elif sub == "caller":
        if not isinstance(workflow, DesignReviewWorkflow):
            raise RunnerError(f"run caller is only supported for design-review runs (got {workflow.run_kind})")
        result = workflow.caller()
    elif sub == "start-fixer":
        result = workflow.start_fixer()
    elif sub == "notify":
        result = workflow.notify(args.title, body=args.body, sound=args.sound)
    elif sub == "phase":
        result = workflow.phase(args.name)
    elif sub == "finish":
        if isinstance(workflow, DesignReviewWorkflow):
            if args.commits.strip():
                raise RunnerError("--commits is only supported for code review runs")
            result = workflow.finish(report_file=args.report_file)
        elif isinstance(workflow, DelegateWorkflow):
            if args.report_file is not None:
                raise RunnerError("--report-file is only supported for design-review runs")
            if args.commits.strip():
                raise RunnerError("--commits is only supported for code review runs")
            result = workflow.finish()
        else:
            if args.report_file is not None:
                raise RunnerError("--report-file is only supported for design-review runs")
            result = workflow.finish(args.commits.split(","))
    else:
        raise RunnerError(f"unknown run subcommand {sub!r}")
    if "autodecide" not in result and getattr(workflow, "run_kind", "review") != "delegate":
        result["autodecide"] = autodecide_now(workflow)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def dispatch(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    if args.cmd is None:
        build_parser().print_help()
        return 2
    if args.cmd == "profiles":
        return cmd_profiles(args, environ)
    if args.cmd == "launch":
        return cmd_launch(args, environ)
    if args.cmd == "design-review":
        return cmd_design_review(args, environ)
    if args.cmd == "delegate":
        return cmd_delegate(args, environ)
    if args.cmd == "status":
        return cmd_status(args, environ)
    if args.cmd == "report":
        return cmd_report(args, environ)
    if args.cmd == "close":
        return cmd_close(args, environ)
    if args.cmd == "exclusive":
        return cmd_exclusive(args, environ)
    if args.cmd == "run":
        return cmd_run(args, environ)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return dispatch(args, os.environ)
    except ConfigError as e:
        print("config error:\n" + "\n".join(e.errors), file=sys.stderr)
        return 1
    except (LaunchError, DesignReviewError, DelegateError, RunnerError, SessionError, gitutil.GitError, RenderError) as e:
        print(str(e), file=sys.stderr)
        return 1
    except (OSError, KeyError) as e:
        print(f"herdr-review: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
