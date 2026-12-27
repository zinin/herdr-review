"""Shared AgentPool lifecycle base class for multi-agent workflows inside herdr."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Callable, Mapping

from . import PROMPTS_DIR, agy, exclusive, gitutil
from .config import ConfigError, is_secretish, launch_environ, load_config
from .dialogs import (
    MCP_UNCHECKED,
    REFUSALS,
    SCREEN_LINES,
    codex_session_ready,
    codex_update_complete,
    codex_update_running,
    codex_update_started,
    grok_background,
    mcp_check,
    recognize,
    resolve_startup_dialog,
    screen_changed_materially,
)
from .herdr import Herdr, HerdrResult, response_id
from .kinds import startup_env
from .layout import plan_grid
from .render import render_file
from .session import (
    KNOWN_TAB_SUFFIXES,
    RunKindSpec,
    SessionError,
    format_tab_label,
    matches_herdr_session,
    spec_for,
    terminal_owner,
)
from .status import TERMINAL_STATES, RunStatus, StatusError, now_iso, valid_codex_update_deadline

REQUIRED_HEADINGS = ("### Critical Issues", "### Important Issues", "### Minor Issues", "### Assessment")
HEADING_LINE = re.compile(r"^\s*#{1,6}\s")
BRACKETED = re.compile(r"\[[^\]]+\]")
STATE_CLASS = {
    "starting": "working",
    "prompt_stalled": "stalled",
    "working": "working",
    "idle": "settled",
    "done": "settled",
    "blocked": "blocked",
    "blocked-start": "blocked",
    "unknown": "unknown",
    "gone": "gone",
    "failed": "failed",
    "collected": "collected",
}
# `prompt` refuses these: the state holds a result that re-prompting would destroy.
# The other terminal states (`failed`, `gone`) are a manual rescue path and stay allowed.
PROMPT_REFUSED_STATES = {"collected"}
PENDING_CLASSES = ("working", "stalled", "blocked", "unknown")
LABEL_SUFFIX = {
    "starting": " ⏳", "working": " ⏳", "prompt_stalled": " ⏳",
    "collected": " ✓", "failed": " ✗", "gone": " ✗",
    "blocked": " ❓", "blocked-start": " ❓",
}
FIXER_DONE_STATES = {"idle", "done"}
PROMPT_TIMEOUT_MS = 30000
LAST_SCREEN_LINES = 40
CODEX_PANE_HISTORY_LINES = 10000
CODEX_BASELINE_MIN_LINES = 3  # tail alignment needs complete, unique retained context
CODEX_UPDATE_TIMEOUT_SEC = 600
LIVE_STATUSES = ("idle", "working", "blocked", "done", "unknown")
# Codes the herdr client raises when it could not reach herdr at all. They say nothing about
# the agent, so they must never take one out of the run.
HERDR_ERROR_CODES = ("herdr_not_found", "herdr_failed", "timeout")
OBSERVE_ATTEMPTS = 3
# An agent herdr reports idle or done stays `working` while it waits for its own background work (_background_work):
# for this long after the last sign of that work, which covers the seconds before the agent's next step; and on
# grok's status line or agy's state alone, without a wrapper of the build queue, for at most this long in a row.
BUSY_GRACE_SEC = 30
SCREEN_BUSY_LIMIT_SEC = 1800
# The reason of an agy agent whose sensor says it waits for a confirmation: blocked, whatever herdr reports.
AGY_CONFIRM_REASON = "agy waits for a confirmation"
# The reason returned by live_agent_view when the recorded agent exited and another agent runs in its pane.
ANOTHER_AGENT_REASON = "another agent runs in its pane"
# herdr's statuses that do not show an agent at work: under them the runner looks for its background work.
QUIET_STATUSES = ("idle", "done", "unknown")
BUSY_FIELDS = ("background", "busy_seen_at", "screen_busy_since", "screen_busy_logged")
# close --force reads status.json again after every round of closes, for the tabs a live orchestrator opened
# meanwhile; past this many rounds, a tab that still appears is left open for another close --force.
CLOSE_ROUNDS = 3
# drift_status when the tree changed but no `git status --short` line is new or gone since launch. An untracked
# directory shows as one `?? dir/` line, so a file that appears, changes or is deleted inside it adds no line.
DRIFT_NOTHING_NEW_OR_GONE = (
    "no line of `git status --short` is new or gone since launch: a file appeared, changed or was deleted inside an"
    " untracked directory that was already there at launch, the content of a file that was already uncommitted at"
    " launch changed — an edit or a revert, by an agent or by the user — or a commit landed"
)
# How drift_status marks a line of the launch whose path no line shows now: uncommitted work reverted,
# stashed or committed.
DRIFT_GONE = "gone since launch: "


class RunnerError(Exception):
    """The runner itself cannot work — exit 1 for the orchestrator."""


def retry_text(path: str, why: str, prompt: str | None = None) -> str:
    hint = f" Read {prompt} and follow it exactly." if prompt else ""
    return f"You have not written a valid review to {path} ({why}).{hint} Write your complete review there now, in the required format, and reply DONE."


def not_found(r: HerdrResult) -> bool:
    """herdr answered that the tab, pane or agent does not exist; `herdr_not_found` is the binary missing."""
    return bool(r.error_code) and r.error_code.endswith("not_found") and r.error_code not in HERDR_ERROR_CODES


def appended_pane_output(baseline: str | None, screen: str | None) -> str | None:
    """Return only proven appended text; missing or ambiguous retained context fails closed."""
    if not isinstance(baseline, str) or screen is None:
        return None
    if screen.startswith(baseline):
        return screen[len(baseline):]
    matches: list[tuple[int, str]] = []
    offset = 0
    for line in baseline.splitlines(keepends=True)[:-1]:
        offset += len(line)
        overlap = baseline[offset:]
        if overlap and screen.startswith(overlap):
            matches.append((offset, overlap))
    if len(matches) != 1:
        return None
    offset, overlap = matches[0]
    complete_lines = sum(bool(line.strip()) and line.endswith("\n") for line in overlap.splitlines(keepends=True))
    if (complete_lines < CODEX_BASELINE_MIN_LINES or baseline.find(overlap) != offset
            or screen.rfind(overlap) != 0):
        return None
    return screen[len(overlap):]


def template_filler_lines(template_name: str = "reviewer.md") -> set[str]:
    """The reviewer template's own bracketed lines, so a verbatim copy of it is not a review.

    Empty when the template cannot be read: a missing template must never block a valid review.
    """
    try:
        text = (PROMPTS_DIR / template_name).read_text(encoding="utf-8")
    except OSError:
        return set()
    return {line.strip() for line in text.splitlines() if BRACKETED.search(line)}


def section_body(text: str, heading: str) -> list[str]:
    """The lines under <heading>, up to the next heading of any level."""
    body: list[str] = []
    inside = False
    for line in text.splitlines():
        if HEADING_LINE.match(line):
            if inside:
                break
            inside = line.strip().startswith(heading)
            continue
        if inside:
            body.append(line)
    return body


def still_listed(path: str, paths: set[str]) -> bool:
    """Whether <path>, of a `git status --short` line of the launch, is among the <paths> of the lines now.
    An untracked `dir/` is while a path under it is: a file of it staged since shows by its own path. Any
    path is while an untracked `dir/` above it is: unstaged since, it shows only as that directory."""
    if any(p.endswith("/") and path.startswith(p) for p in paths):
        return True
    return any(p.startswith(path) for p in paths) if path.endswith("/") else path in paths


def same_commits(passed: list[str], computed: list[str]) -> bool:
    """Compare two hash lists that may be abbreviated to different lengths."""
    width = min((len(h) for h in [*passed, *computed]), default=0)
    if not width:
        return not passed and not computed
    return {h[:width] for h in passed} == {h[:width] for h in computed}


def check_review_file(path: Path, template_name: str = "reviewer.md") -> tuple[bool, str]:
    path = Path(path)
    if not path.exists():
        return False, "file missing"
    text = path.read_text(encoding="utf-8", errors="replace")
    if not text.strip():
        return False, "file empty"
    missing = [h for h in REQUIRED_HEADINGS if not re.search(r"^\s*" + re.escape(h), text, re.MULTILINE)]
    if missing:
        return False, "missing sections: " + ", ".join(missing)
    filler = template_filler_lines(template_name)
    if not any(line.strip() and line.strip() not in filler for line in section_body(text, "### Assessment")):
        return False, "### Assessment has no content"
    return True, ""


class AgentPool:
    def __init__(
        self,
        run_dir: Path,
        herdr: Herdr | None = None,
        poll_sec: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        wall_clock: Callable[[], float] = time.time,
        read_only: bool = False,
        environ: Mapping[str, str] | None = None,
    ):
        self.run_dir = Path(run_dir)
        try:
            self.status = RunStatus.load(self.run_dir)
            self.run = self.status.run_json()
            self.spec: RunKindSpec = spec_for(self.run)
        except (StatusError, SessionError) as e:
            raise RunnerError(str(e)) from e
        self.run_kind: str = self.spec.kind
        self.log_path = self.run_dir / "runner.log"
        self._config = None
        self._config_error: str | None = None
        self._read_only = read_only
        self._environ = environ
        self.herdr = herdr if herdr is not None else Herdr()
        self.herdr.log = (lambda line: None) if read_only else self.log
        self.herdr.mask_values = self._secret_values()
        self.poll_sec = poll_sec
        self.clock = clock
        self.sleep = sleep
        self.wall_clock = wall_clock

    # ----- infrastructure
    def log(self, line: str) -> None:
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(f"{now_iso()} {line}\n")

    def _reload(self) -> None:
        """Read status.json again: another process of the run may have written it since."""
        try:
            self.status = RunStatus.load(self.run_dir)
        except StatusError as e:
            raise RunnerError(str(e)) from e

    def _call_load_config(self, environ: Mapping[str, str]):
        return load_config(environ=environ)

    def _load_config(self):
        if self._config is None and self._config_error is None:
            try:
                env = os.environ if self._environ is None else self._environ
                self._config = self._call_load_config(launch_environ(env))
            except ConfigError as e:
                self._config_error = str(e)
                if not self._read_only:
                    self.log(f"config unavailable, profile env not applied: {e}")
        return self._config

    def _spec_env_keys(self, profile: str) -> list[str]:
        for spec in self.run.get("reviewers") or []:
            if spec.get("profile") == profile:
                return list(spec.get("env_keys") or [])
        for role in ("orchestrator", "fixer", "worker"):
            spec = self.run.get(role) or {}
            if spec.get("profile") == profile:
                return list(spec.get("env_keys") or [])
        return []

    def _profile_env(self, profile: str) -> dict[str, str]:
        cfg = self._load_config()
        if cfg is not None and profile in cfg.profiles:
            return dict(cfg.profiles[profile].env)
        if self._spec_env_keys(profile):
            raise RunnerError(
                f"config unavailable, cannot apply env for profile '{profile}': {self._config_error}"
            )
        return {}

    def _secret_values(self) -> list[str]:
        cfg = self._load_config()
        if cfg is None:
            return []
        return [v for p in cfg.profiles.values() for k, v in p.env.items() if is_secretish(k, v)]

    @property
    def run_id(self) -> str:
        return self.run["run_id"]

    @property
    def repo(self) -> str:
        return self.run["repo"]

    @property
    def layout(self) -> str:
        return self.run.get("layout", "tabs")

    def _base_env(self) -> dict[str, str]:
        # GIT_OPTIONAL_LOCKS=0: an agent's `git status` no longer takes .git/index.lock from under the owner's own
        # `git commit`. `git diff` ignores the variable and still refreshes the index when it finds stat-only changes;
        # the locks that `git add` and `git commit` need are not optional and stay.
        return {"HERDR_REVIEW_RUN": str(self.run_dir), "GIT_OPTIONAL_LOCKS": "0"}

    def _agent_env(self, name: str, profile: str, kind: str) -> dict[str, str]:
        """An agent's environment: the run's, then what its kind takes from the run (kinds.startup_env: an opencode
        agent's session config), then its profile's env, which may override both, then its own name, which
        `herdr-review exclusive` records as the holder of the build queue."""
        return {
            **self._base_env(),
            **startup_env(kind, self.run_dir, interactive=self.spec.interactive_opencode),
            **self._profile_env(profile),
            exclusive.AGENT_ENV: name,
        }

    def _agent(self, name: str) -> dict:
        try:
            return self.status.agent(name)
        except StatusError as e:
            raise RunnerError(str(e)) from e

    def _summary(self, name: str) -> dict:
        a = self.status.agent(name)
        out = {"state": a["state"], "tab": a.get("tab"), "pane": a.get("pane"), "reason": a.get("reason"),
               "background": a.get("background"),
               "codex_update_pending": bool(a.get("codex_update_pending")), "update_restarts": int(a.get("update_restarts", 0))}
        if a["state"] not in TERMINAL_STATES and self._restart_busy(name):
            out["codex_restart_pending"] = True
        return out

    def _prompt_file(self, file: str | Path) -> Path:
        p = Path(file).expanduser()
        if not p.is_absolute():
            p = Path(self.repo) / p
        p = p.resolve()
        if not p.is_file():
            raise RunnerError(f"prompt file not found: {p}")
        return p

    def _terminal_text(self, file: Path) -> str:
        return render_file(PROMPTS_DIR / "terminal.md", {"FILE": str(file)}).strip()

    # ----- labels
    def _notification_tag(self) -> str:
        raw = self.run.get("tab_title")
        return raw.strip() if isinstance(raw, str) and raw.strip() else self.run_id

    def _base_label(self, name: str) -> str:
        a = self.status.agent(name)
        stored = a.get("tab_label")
        if isinstance(stored, str) and stored:
            return stored
        return format_tab_label(
            self.run_kind,
            self.run.get("tab_title"),
            run_id=self.run_id,
            tab_prefix=self.spec.tab_prefix,
            role=a.get("role") or "reviewer",
            profile=a.get("profile"),
            multi_model=len(self.run.get("reviewers") or []) > 1,
        )

    def _label(self, name: str, state: str) -> str:
        a = self.status.agent(name)
        fixer = a.get("role") == "fixer"
        suffix = LABEL_SUFFIX.get(state, "")
        # A reviewer in idle/done is waiting for `collect` to judge it, so it stays unmarked.
        # The fixer has no such step: once it has been given a task, idle/done means that task
        # is finished. Before its first prompt it is idle too, and that is not a finished batch.
        if not suffix and fixer and state in FIXER_DONE_STATES and a.get("prompt_confirmed", a.get("prompted")):
            suffix = " ✓"
        return self._base_label(name) + suffix

    def _rename_tab_if_ours(self, tab: str, label: str) -> None:
        """Rename <tab> while it is still this run's: a name the user gave it, or someone else's tab, stays as it is."""
        verdict = self._check_tab(tab, "relabel", what="not renamed")
        if verdict == "ours":
            self.herdr.tab_rename(tab, label)
        elif verdict not in ("gone", "foreign"):
            self.log(f"relabel: cannot check {tab}: {verdict}; not renamed")

    def _relabel(self, name: str, state: str) -> None:
        a = self.status.agent(name)
        label = self._label(name, state)
        if self.layout == "tabs" and a.get("tab"):
            self._rename_tab_if_ours(a["tab"], label)
        elif a.get("pane"):
            self.herdr.pane_rename(a["pane"], label)

    def _relabel_orch(self, suffix: str) -> None:
        o = self.status.data.get("orchestrator") or {}
        if o.get("tab"):
            stored = o.get("tab_label")
            base = stored if isinstance(stored, str) and stored else format_tab_label(
                self.run_kind,
                self.run.get("tab_title"),
                run_id=self.run_id,
                tab_prefix=self.spec.tab_prefix,
                role="orchestrator",
                multi_model=True,
            )
            self._rename_tab_if_ours(o["tab"], f"{base}{suffix}")

    def _set_state(self, name: str, state: str, reason: str | None = None, last_screen: str | None = None, *, generation: int | None = None) -> bool:
        a = self.status.agent(name)
        if state in TERMINAL_STATES:
            # An agent out of the run waits for nothing: its reason, not its last background work, tells why.
            for key in BUSY_FIELDS:
                a.pop(key, None)
        elif state != "working":
            # `background` names what keeps an agent working: any other state has none. When that work was last seen,
            # and the stretch of grok's status line, stay for the next look.
            a["background"] = None
        if reason is None and state not in ("blocked", "blocked-start") and a.get("reason") == AGY_CONFIRM_REASON:
            a["reason"] = None      # set_agent_state keeps a reason it is not given, and agy's dialog is gone
        accepted = self.status.set_agent_state(name, state, reason=reason, last_screen=last_screen, generation=generation)
        if not accepted and self.status.agent(name)["state"] not in TERMINAL_STATES:
            self._observe(name)
        self._relabel(name, self.status.agent(name)["state"])
        return accepted

    def _set_reason(self, name: str, reason: str, *, generation: int | None = None) -> None:
        """Record why herdr could not be asked, or what an agy agent waits for, without touching the agent's own
        state."""
        generation = self._codex_generation(name) if generation is None else generation
        self.status.agent(name)["reason"] = reason
        self.status.mark_agent(name, generation=generation)
        self.status.save()
        if not self._generation_current(name, generation):
            self._observe(name)

    def _pane_screen(self, pane: str, *, lines: int = LAST_SCREEN_LINES) -> str | None:
        """A pane dump for status.json — masked, because it can hold an echoed secret."""
        text = self.herdr.pane_read(pane, lines=lines)
        return self.herdr.mask(text) if text is not None else None

    def _last_screen(self, name: str) -> str | None:
        a = self.status.agent(name)
        return self._pane_screen(a["pane"]) if a.get("pane") else None

    # ----- placement
    def _orch_pane(self) -> tuple[str | None, str]:
        o = self.status.data.get("orchestrator") or {}
        if not o.get("pane"):
            raise RunnerError("orchestrator pane is unknown in status.json")
        return o.get("tab"), o["pane"]

    def _place_tabs(self, specs: list[dict], label_of: Callable[[dict], str]) -> dict[str, tuple[str, str]]:
        out: dict[str, tuple[str, str]] = {}
        created: list[tuple[str, str, str]] = []
        multi_model = len(specs) > 1
        try:
            for s in specs:
                env = self._agent_env(s["name"], s["profile"], s["kind"])
                base_label = format_tab_label(
                    self.run_kind,
                    self.run.get("tab_title"),
                    run_id=self.run_id,
                    tab_prefix=self.spec.tab_prefix,
                    role="reviewer",
                    profile=label_of(s),
                    multi_model=multi_model,
                )
                r = self.herdr.tab_create(self.run["workspace_id"], self.repo, base_label, env)
                if not r.ok or not r.result:
                    raise RunnerError(f"herdr tab create failed: {r.error_code}: {r.message}")
                try:
                    tab, pane = r.result["tab"]["tab_id"], r.result["root_pane"]["pane_id"]
                except (KeyError, TypeError) as e:
                    raise RunnerError(f"unexpected `tab create` response: {(r.text or '')[:300]}") from e
                terminal_id = response_id(r.result, "root_pane", "terminal_id")
                out[s["name"]] = (tab, pane)
                self.status.add_agent(
                    s["name"], role="reviewer", profile=s["profile"], kind=s["kind"], state="starting",
                    tab=tab, pane=pane, tab_label=base_label, terminal_id=terminal_id,
                    result_file=str(self.run_dir / "reviews" / f"{s['profile']}.md"),
                )
                self._relabel(s["name"], "starting")
                created.append((s["name"], tab, pane))
        except RunnerError:
            self._rollback_reviewers(created)
            raise
        return out

    def _place_grid(self, specs: list[dict]) -> dict[str, tuple[str | None, str, str | None]]:
        tab, orch_pane = self._orch_pane()
        steps, assign = plan_grid(len(specs))
        ids = {"orch": orch_pane}
        tids: dict[str, str | None] = {}
        owner = {sym: specs[i] for i, sym in enumerate(assign)}
        created_panes: list[str] = []
        try:
            for step in steps:
                spec = owner.get(step.result)
                env = self._agent_env(spec["name"], spec["profile"], spec["kind"]) if spec else self._base_env()
                r = self.herdr.pane_split(ids[step.target], step.direction, step.ratio, self.repo, env)
                if not r.ok or not r.result:
                    raise RunnerError(f"herdr pane split failed: {r.error_code}: {r.message}")
                try:
                    pane_id = r.result["pane"]["pane_id"]
                except (KeyError, TypeError) as e:
                    raise RunnerError(f"unexpected `pane split` response: {(r.text or '')[:300]}") from e
                tids[step.result] = response_id(r.result, "pane", "terminal_id")
                ids[step.result] = pane_id
                created_panes.append(pane_id)
        except RunnerError:
            for pane in reversed(created_panes):
                self.herdr.pane_close(pane)
            raise
        return {s["name"]: (tab, ids[assign[i]], tids.get(assign[i])) for i, s in enumerate(specs)}

    def _rollback_reviewers(self, created: list[tuple[str, str | None, str]]) -> None:
        for name, tab, pane in reversed(created):
            if self.layout == "tabs" and tab:
                self.herdr.tab_close(tab)
            elif pane:
                self.herdr.pane_close(pane)
            self.status.remove_agent(name)
        if created:
            self.status.save()

    # ----- agent control
    @staticmethod
    def _codex_has_session(agent: dict | None) -> bool:
        session = agent.get("agent_session") if isinstance(agent, dict) else None
        return (isinstance(session, dict) and session.get("agent") == "codex" and session.get("kind") in ("id", "path")
                and isinstance(session.get("value"), str) and bool(session["value"]))

    def _codex_generation(self, name: str) -> int | None:
        a = self.status.agent(name)
        return int(a.get("codex_launch_generation", 0)) if a.get("role") == "reviewer" and a.get("kind") == "codex" else None

    def _generation_current(self, name: str, generation: int | None, *, observation: dict | None = None) -> bool:
        if generation is None:
            return True
        try:
            return self.status.codex_generation_current(name, generation, observation=observation)
        except StatusError as e:
            raise RunnerError(str(e)) from e

    def _restart_busy(self, name: str) -> bool:
        return self._codex_generation(name) is not None and self.status.codex_restart_busy(name)

    def _start_current(self, name: str, generation: int | None) -> bool:
        """Passive startup belongs to a current, nonterminal Codex launch."""
        if self._restart_busy(name):
            self._generation_current(name, generation)
            return False
        if not self._generation_current(name, generation):
            self._observe(name)
            return False
        return generation is None or self.status.agent(name)["state"] not in TERMINAL_STATES

    def _codex_pane_output(self, name: str, *, generation: int | None = None) -> str | None:
        """Read launch-attributed history independently of the short diagnostic screen."""
        generation = self._codex_generation(name) if generation is None else generation
        a = self.status.agent(name)
        if (generation is None or int(a.get("codex_launch_generation", 0)) != generation
                or a.get("codex_pane_baseline_generation") != generation
                or not isinstance(a.get("codex_pane_baseline"), str) or not a.get("pane")):
            return None
        history = self._pane_screen(a["pane"], lines=CODEX_PANE_HISTORY_LINES)
        return appended_pane_output(a["codex_pane_baseline"], history)

    def _close_codex_startup(self, name: str, *, generation: int | None = None) -> None:
        a = self.status.agent(name)
        a.update(codex_startup_closed=True, codex_startup_pending=False,
                 codex_update_seen=False, codex_update_pending=False, codex_update_deadline=None)
        if a["state"] not in TERMINAL_STATES:
            a.update(reason=None, last_screen=None)
        self.status.mark_agent(name, generation=generation)
        self.status.save()

    def _ensure_codex_update_deadline(self, name: str, *, generation: int | None = None) -> None:
        a = self.status.agent(name)
        if (self._codex_generation(name) is None or not a.get("codex_startup_pending")
                or a.get("codex_startup_closed") or not a.get("codex_update_pending")):
            return
        if valid_codex_update_deadline(a.get("codex_update_deadline")) is None:
            a["codex_update_deadline"] = self.wall_clock() + CODEX_UPDATE_TIMEOUT_SEC
        # The locked merge also adopts an earlier deadline saved by a concurrent observer.
        self.status.mark_agent(name, generation=generation)
        self.status.save()

    def _expire_codex_update(self, name: str, *, generation: int | None = None) -> bool:
        """Called after a live observation has handled session, exit and blocked precedence."""
        a = self.status.agent(name)
        deadline = valid_codex_update_deadline(a.get("codex_update_deadline"))
        if (not a.get("codex_update_pending") or a.get("codex_startup_closed")
                or a["state"] in TERMINAL_STATES or deadline is None or self.wall_clock() < deadline):
            return False
        screen = self._last_screen(name)
        if screen is None:
            visible = self.herdr.agent_read(name, source="visible", lines=SCREEN_LINES)
            screen = self.herdr.mask(visible) if visible is not None else None
        a["codex_update_pending"] = False
        reason = f"Codex startup update did not finish within {CODEX_UPDATE_TIMEOUT_SEC} seconds"
        self._set_state(name, "failed", reason=reason, last_screen=screen, generation=generation)
        return True

    def _record_codex_update(self, name: str, screen: str, *, generation: int | None = None) -> bool:
        """Record live agent output or the proven appended pane output of this launch."""
        a = self.status.agent(name)
        if not a.get("codex_startup_pending") or a.get("codex_startup_closed"):
            return False
        seen, pending = bool(a.get("codex_update_seen")), bool(a.get("codex_update_pending"))
        if codex_update_started(screen):
            a["codex_update_seen"] = True
        if codex_update_running(screen):
            a["codex_update_pending"] = True
        elif codex_update_started(screen):
            a["codex_update_pending"] = False  # the menu still needs an answer
        if (seen, pending) != (bool(a.get("codex_update_seen")), bool(a.get("codex_update_pending"))):
            self.status.mark_agent(name, generation=generation)
            self.status.save()
        self._ensure_codex_update_deadline(name, generation=generation)
        return bool(a.get("codex_update_pending"))

    def _refresh_codex_update(self, name: str, agent: dict | None = None, *, generation: int | None = None) -> bool:
        """Discover late startup updates; close the window when a real session is confirmed."""
        a = self.status.agent(name)
        if not a.get("codex_startup_pending") or a.get("codex_startup_closed"):
            return False
        if self._codex_has_session(agent):
            self._close_codex_startup(name, generation=generation)
            return False
        screen = self.herdr.agent_read(name, source="visible", lines=SCREEN_LINES)
        if screen is None:
            screen = self._codex_pane_output(name, generation=generation)
        if screen is not None and codex_session_ready(screen):
            self._close_codex_startup(name, generation=generation)
            return False
        return self._record_codex_update(name, screen or "", generation=generation)

    def _restart_after_codex_update(self, name: str, screen: str | None, *, gone: bool = False, generation: int | None = None) -> str | None:
        """Return 'restarted', 'changed', or None; screen must be this launch's proven pane suffix."""
        generation = self._codex_generation(name) if generation is None else generation
        if not self._generation_current(name, generation):
            return "changed"
        a = self.status.agent(name)
        if (a.get("role") != "reviewer" or a.get("kind") != "codex" or not a.get("codex_update_seen")
                or not a.get("codex_startup_pending") or a.get("codex_startup_closed")
                or not screen or not codex_update_complete(screen)):
            return None
        if int(a.get("update_restarts", 0)) >= 1:
            self.log(f"{name}: successful Codex update exit; automatic restart already used")
            return None
        if not gone:
            observed = self.herdr.agent_get(name)
            if not self._generation_current(name, generation):
                return "changed"
            if observed.ok or observed.error_code != "agent_not_found":
                return None
        spec = next((s for s in self.run.get("reviewers", []) if s["name"] == name and s["kind"] == "codex"), None)
        if not spec or not a.get("pane"):
            return None
        # Keep exit observations outside the claim, startup and first prompt; fail uses status.lock.
        with self.status.codex_restart_guard(name) as acquired:
            if not acquired:
                self._generation_current(name, generation)
                return "changed"
            try:
                claimed = self.status.claim_codex_update_restart(name)
            except StatusError as e:
                raise RunnerError(str(e)) from e
            if not claimed:
                self.status.save()
                return "changed"
            self._relabel(name, "starting")
            self.log(f"{name}: restarting after successful Codex update in {a['pane']}")
            self._start_agent(name, spec, a["pane"])
            if a["state"] == "idle" and not a.get("codex_update_pending"):
                self._send_review_prompt(name)
            return "restarted"

    def _agent_exited(self, name: str, *, generation: int | None = None) -> None:
        generation = self._codex_generation(name) if generation is None else generation
        screen = self._last_screen(name)
        update_output = self._codex_pane_output(name, generation=generation)
        self._record_codex_update(name, update_output or "", generation=generation)
        recovery = self._restart_after_codex_update(name, update_output, gone=True, generation=generation)
        if recovery == "changed":
            self._observe(name)
        elif recovery is None:
            a = self.status.agent(name)
            if "codex_update_pending" in a:
                a["codex_update_pending"] = False
            if self._set_state(name, "gone", reason="agent exited", last_screen=screen, generation=generation):
                # Nobody runs `run fail` on a gone agent: a command its CLI left would hold the queue up to its --timeout.
                self._stop_queue_holder(agent=name)

    def _agy_poll_sec(self, default: float = agy.READY_POLL_SEC) -> float:
        return min(self.poll_sec, default) if self.poll_sec > 0 else default

    def _agy_agent_alive(self, name: str) -> bool:
        res = self.herdr.agent_get(name)
        return not (not res.ok and res.error_code == "agent_not_found")

    def _start_agent(
        self,
        name: str,
        spec: dict,
        pane: str,
        *,
        agy_ready_timeout_sec: float = agy.READY_TIMEOUT_SEC,
    ) -> bool:
        a = self.status.agent(name)
        generation = self._codex_generation(name)
        codex_reviewer = spec["kind"] == "codex" and a.get("role") == "reviewer"
        if codex_reviewer:
            a.update(codex_startup_pending=True, codex_update_seen=False, codex_update_pending=False,
                     codex_pane_baseline=self._pane_screen(pane, lines=CODEX_PANE_HISTORY_LINES), codex_pane_baseline_generation=generation)
            self.status.mark_agent(name, generation=generation)
            self.status.save()
            if not self._start_current(name, generation):
                return False
        r = self.herdr.agent_start(name, spec["kind"], pane, spec["args"])
        if not self._start_current(name, generation):
            return False
        if r.ok:
            if spec["kind"] == "agy":
                ready = agy.wait_for_state(
                    self.run_dir,
                    name,
                    check_alive=lambda: self._agy_agent_alive(name),
                    timeout_sec=agy_ready_timeout_sec,
                    poll_sec=self._agy_poll_sec(agy.READY_POLL_SEC),
                    clock=self.clock,
                    sleep=self.sleep,
                )
                self._reload()
                a = self.status.agent(name)
                if a["state"] in TERMINAL_STATES:
                    return False
                if ready.status == "exited":
                    return self._set_state(
                        name,
                        "failed",
                        reason="agent exited before its interface was ready",
                        last_screen=self._pane_screen(pane),
                        generation=generation,
                    )
                if ready.status == "timeout":
                    self.log(
                        f"{name}: no agy state file within {int(agy_ready_timeout_sec)}s; "
                        f"going by herdr's status alone"
                    )
                    a["agy_state_missing"] = True
                    self.status.mark_agent(name, generation=generation)
                    self.status.save()
                elif ready.status == "ready" and ready.state is not None and not agy.is_settled_ready(ready.state):
                    self.log(
                        f"{name}: agy state did not settle within {int(agy.READY_SETTLE_SEC)}s "
                        f"(agent_state={ready.state.get('agent_state')!r}, "
                        f"context_window={ready.state.get('context_window')!r}); proceeding"
                    )
            # herdr 0.9.0 takes Claude Code's MCP dialog with several servers for an idle agent: look
            # before a prompt is typed into it. An agent whose screen herdr could not read is blocked-start,
            # for the orchestrator to look at.
            outcome, blocked = mcp_check(self.herdr, name, kind=spec["kind"]), MCP_UNCHECKED
        elif r.error_code == "agent_not_ready":
            outcome, blocked = resolve_startup_dialog(self.herdr, name, kind=spec["kind"]), r.message
            if outcome.resolved:
                self.log(f"{name}: startup dialog resolved automatically")
        else:
            screen = self._pane_screen(pane)
            if codex_reviewer and r.error_code not in HERDR_ERROR_CODES:
                update_output = self._codex_pane_output(name, generation=generation)
                self._record_codex_update(name, update_output or "", generation=generation)
                recovery = self._restart_after_codex_update(name, update_output, generation=generation)
                if recovery:
                    if recovery == "changed":
                        self._observe(name)
                    return recovery == "restarted"
            if not self._start_current(name, generation):
                return False
            return self._set_state(name, "failed", reason=f"{r.error_code}: {r.message}", last_screen=screen, generation=generation)
        if not self._start_current(name, generation):
            return False
        if codex_reviewer:
            # An idle update picker can consume the prompt's Enter; the running installer is a separate state.
            if self._codex_has_session((r.result or {}).get("agent")) or outcome.codex_ready:
                self._close_codex_startup(name, generation=generation)
            else:
                a["codex_update_seen"] = outcome.codex_update
                a["codex_update_pending"] = outcome.codex_updating
                self._ensure_codex_update_deadline(name, generation=generation)
        if codex_reviewer and not outcome.resolved and not outcome.refusal and a.get("codex_startup_pending"):
            update_output = self._codex_pane_output(name, generation=generation)
            self._record_codex_update(name, update_output or "", generation=generation)
            recovery = self._restart_after_codex_update(name, update_output, generation=generation)
            if recovery:
                if recovery == "changed":
                    self._observe(name)
                return recovery == "restarted"
        if not self._start_current(name, generation):
            return False
        if outcome.refusal:
            self.log(f"{name}: startup dialog refused: {outcome.refusal}")
            return self._set_state(name, "failed", reason=outcome.refusal, last_screen=self._pane_screen(pane), generation=generation)
        if a.get("codex_update_pending"):
            return self._set_state(name, "prompt_stalled", reason="Codex startup update is running", generation=generation)
        if outcome.resolved:
            return self._set_state(name, "idle", generation=generation)
        return self._set_state(name, "blocked-start", reason=blocked, generation=generation)

    def _agy_screen_refusal_allowed(self, name: str, state: dict | None) -> bool:
        """Whether agy login/trust phrase detection on visible screen may fail <name>.

        Allowed before the first prompt, without a sensor state file, or while context_window is 0;
        once a session is active (prompted with context_window > 0), visible text may quote dialog phrases.
        """
        if not self.status.agent(name).get("prompted"):
            return True
        if state is None:
            return True
        cw = state.get("context_window")
        return isinstance(cw, int) and not isinstance(cw, bool) and cw == 0

    def _send_agent_prompt(
        self,
        name: str,
        text: str,
        *,
        timeout_ms: int = PROMPT_TIMEOUT_MS,
        allow_agy_retry: bool = True,
        revive_terminal: bool = False,
        _retry_before_state: dict | None = None,
        _retry_prior_error: bool = False,
        _retry_had_sensor: bool = False,
        _retry_stalled_result: HerdrResult | None = None,
        _is_agy_retry: bool = False,
    ) -> HerdrResult:
        if self.status.agent(name).get("kind") != "agy":
            return self.herdr.agent_prompt(name, text, until="working", timeout_ms=timeout_ms)
        if _is_agy_retry:
            latest_state = self._agy_state(name)
            if agy.confirms(latest_state):
                self.log(f"{name}: {AGY_CONFIRM_REASON} before retry; not sending a second prompt")
                return HerdrResult(False, 1, error_code="agy_confirm", message=AGY_CONFIRM_REASON)
            st = agy.prompt_status(latest_state, before_state=_retry_before_state)
            if st == "working":
                self.log(f"{name}: agy sensor reports new work before retry; not sending a second prompt")
                return HerdrResult(True, 0)
            if st == "confirm":
                self.log(f"{name}: {AGY_CONFIRM_REASON} before retry; not sending a second prompt")
                return HerdrResult(False, 1, error_code="agy_confirm", message=AGY_CONFIRM_REASON)
            if st == "error" and not _retry_prior_error:
                self.log(f"{name}: agy entered error state before retry; not sending a second prompt")
                return HerdrResult(False, 1, error_code="agy_error", message="agy entered error state after prompt")
            if st == "missing" and _retry_had_sensor:
                self.log(f"{name}: agy state file disappeared before retry; not sending a second prompt")
                return _retry_stalled_result or HerdrResult(
                    False,
                    1,
                    error_code="agent_prompt_stalled",
                    message="agy state file disappeared before retry",
                )
            self.log(f"{name}: agy prompt stalled while sensor stayed idle; retrying once")
            before_state = latest_state
            before_screen = None
            can_retry_state = False
        else:
            before_state = self._agy_state(name)
            prepare_retry = allow_agy_retry and (
                before_state is None or agy.prompt_status(before_state) in ("idle", "error")
            )
            if prepare_retry:
                before_screen = self.herdr.agent_read(name, source="visible", lines=SCREEN_LINES)
                if before_screen is None:
                    before_screen = self.herdr.agent_read(name, source="visible", lines=SCREEN_LINES)
            else:
                before_screen = None
            latest_state = self._agy_state(name)
            if agy.confirms(latest_state):
                self.log(f"{name}: {AGY_CONFIRM_REASON}; nothing sent")
                return HerdrResult(False, 1, error_code="agy_held", message=AGY_CONFIRM_REASON)
            if before_screen is not None and self._agy_screen_refusal_allowed(name, latest_state):
                found = recognize(before_screen, kind="agy")
                if found is not None and found[0] in REFUSALS:
                    self.log(f"{name}: startup dialog refused before prompt: {REFUSALS[found[0]]}")
                    return HerdrResult(False, 1, error_code="agy_refusal_before_prompt", message=REFUSALS[found[0]])
            before_state = latest_state
            can_retry_state = allow_agy_retry and (
                before_state is None or agy.prompt_status(before_state) in ("idle", "error")
            )
        r = self.herdr.agent_prompt(name, text, until="working", timeout_ms=timeout_ms)
        prior_error = isinstance(before_state, dict) and before_state.get("agent_state") == "error"
        check_had_state = False
        if (r.ok or r.error_code in ("agent_prompt_stalled", "timeout")) and (
            before_state is not None or self._agy_state(name) is not None
        ):
            check_had_state = True
            check = agy.confirm_prompt(
                self.run_dir,
                name,
                herdr_ok=r.ok,
                before_state=before_state,
                timeout_sec=0.0 if r.error_code == "timeout" else None,
                poll_sec=self._agy_poll_sec(agy.PROMPT_POLL_SEC),
                clock=self.clock,
                sleep=self.sleep,
            )
            if (
                prior_error
                and isinstance(check.state, dict)
                and not agy._same_snapshot(check.state, before_state)
                and check.state.get("agent_state") != "error"
            ):
                prior_error = False
            if check.outcome == "working":
                if not r.ok:
                    self.log(f"{name}: herdr reported {r.error_code}, but agy sensor reports new work; not retrying")
                r = HerdrResult(True, 0)
            elif check.outcome == "fallback":
                self.log(
                    f"{name}: agy state file disappeared during prompt confirmation; going by herdr's status alone"
                )
                r = HerdrResult(True, 0)
            elif check.outcome == "confirm":
                self.log(f"{name}: {AGY_CONFIRM_REASON} after prompt")
                r = HerdrResult(False, 1, error_code="agy_confirm", message=AGY_CONFIRM_REASON)
            elif check.outcome == "error":
                self.log(f"{name}: agy entered error state after prompt")
                r = HerdrResult(False, 1, error_code="agy_error", message="agy entered error state after prompt")
            elif r.ok:
                self.log(f"{name}: herdr reported working, but agy sensor stayed idle")
                r = HerdrResult(
                    False,
                    1,
                    error_code="agent_prompt_stalled",
                    message="herdr reported working, but agy sensor stayed idle",
                )
        had_sensor = before_state is not None or check_had_state
        can_retry = can_retry_state and had_sensor
        if can_retry and r.error_code in ("agent_prompt_stalled", "timeout"):
            def recheck_before_retry() -> HerdrResult | None:
                nonlocal prior_error
                current = self._agy_state(name)
                if (
                    prior_error
                    and isinstance(current, dict)
                    and not agy._same_snapshot(current, before_state)
                    and current.get("agent_state") != "error"
                ):
                    prior_error = False
                if agy.confirms(current):
                    self.log(f"{name}: {AGY_CONFIRM_REASON} before retry; not sending a second prompt")
                    return HerdrResult(False, 1, error_code="agy_confirm", message=AGY_CONFIRM_REASON)
                st = agy.prompt_status(current, before_state=before_state)
                if st == "working":
                    self.log(f"{name}: agy sensor reports new work before retry; not sending a second prompt")
                    return HerdrResult(True, 0)
                if st == "confirm":
                    self.log(f"{name}: {AGY_CONFIRM_REASON} before retry; not sending a second prompt")
                    return HerdrResult(False, 1, error_code="agy_confirm", message=AGY_CONFIRM_REASON)
                if st == "error" and not prior_error:
                    self.log(f"{name}: agy entered error state before retry; not sending a second prompt")
                    return HerdrResult(False, 1, error_code="agy_error", message="agy entered error state after prompt")
                if st == "missing" and had_sensor:
                    self.log(f"{name}: agy state file disappeared before retry; not sending a second prompt")
                    return r
                return None

            resolved = recheck_before_retry()
            if resolved is not None:
                return resolved
            again = mcp_check(self.herdr, name, kind="agy")
            resolved = recheck_before_retry()
            if resolved is not None:
                return resolved
            if again.refusal:
                if self._agy_screen_refusal_allowed(name, self._agy_state(name)):
                    self.log(f"{name}: startup dialog refused after stalled prompt: {again.refusal}")
                    return HerdrResult(False, 1, error_code="agy_refusal", message=again.refusal)
                self.log(f"{name}: dialog phrase seen on screen after stalled prompt mid-session; not retrying")
            elif not again.resolved:
                self.log(f"{name}: screen could not be read after stalled prompt; not retrying")
            elif before_screen is None:
                self.log(f"{name}: pre-prompt screen was unavailable; not retrying")
            elif (
                again.screen is not None
                and screen_changed_materially(before_screen, again.screen)
            ):
                self.log(f"{name}: screen changed unexpectedly after stalled prompt; not retrying")
            else:
                if not revive_terminal:
                    self._reload()
                    current_agent = self.status.agent(name)
                    if current_agent["state"] in TERMINAL_STATES:
                        return HerdrResult(
                            False,
                            1,
                            error_code="agent_terminal",
                            message=current_agent.get("reason") or current_agent["state"],
                        )
                return self._send_agent_prompt(
                    name,
                    text,
                    timeout_ms=timeout_ms,
                    allow_agy_retry=False,
                    revive_terminal=revive_terminal,
                    _retry_before_state=before_state,
                    _retry_prior_error=prior_error,
                    _retry_had_sensor=had_sensor,
                    _retry_stalled_result=r,
                    _is_agy_retry=True,
                )
        return r

    def _apply_prompt_result(
        self,
        name: str,
        r: HerdrResult,
        *,
        generation: int | None = None,
        revive_terminal: bool = False,
        spend_retry: bool = False,
        spend_collect_retry: bool = False,
    ) -> None:
        if r.error_code == "agent_terminal":
            return
        generation = self._codex_generation(name) if generation is None else generation
        if generation is not None:
            if spend_retry:
                a = self.status.agent(name)
                a["retries"] = int(a.get("retries", 0)) + 1
                self.status.mark_agent(name, generation=generation)
            if spend_collect_retry:
                a = self.status.agent(name)
                a["collect_retries"] = 1
                self.status.mark_agent(name, generation=generation)
        if not self._generation_current(name, generation):
            self._observe(name)
            return
        if generation is None and not revive_terminal:
            self._reload()
            if self.status.agent(name)["state"] in TERMINAL_STATES:
                return
        if generation is None:
            if spend_retry:
                a = self.status.agent(name)
                a["retries"] = int(a.get("retries", 0)) + 1
                self.status.mark_agent(name, generation=generation)
            if spend_collect_retry:
                a = self.status.agent(name)
                a["collect_retries"] = 1
                self.status.mark_agent(name, generation=generation)
        # Only an explicit prompt of a terminal reviewer can revive it.
        if generation is not None and not revive_terminal and self.status.agent(name)["state"] in TERMINAL_STATES:
            return
        self._refresh_codex_update(name, (r.result or {}).get("agent"), generation=generation)
        if not self._generation_current(name, generation):
            self._observe(name)
            return
        a = self.status.agent(name)
        if generation is not None and not revive_terminal and a["state"] in TERMINAL_STATES:
            return
        if r.ok:
            a["prompted"] = True
            a["prompt_confirmed"] = True
            a["reason"] = None
            a["last_screen"] = None
            if a.get("codex_startup_pending") and not a.get("codex_update_seen") and not a.get("codex_update_pending"):
                self._close_codex_startup(name, generation=generation)
            self._set_state(name, "working", generation=generation)
            return
        code = r.error_code
        if code in ("agent_prompt_stalled", "timeout"):
            a["prompted"] = True
            a["prompt_confirmed"] = False
            self._set_state(name, "prompt_stalled", reason=r.message, generation=generation)
        elif code == "agy_confirm":
            a["prompted"] = True
            a["prompt_confirmed"] = True
            self._set_state(name, "blocked", reason=AGY_CONFIRM_REASON, generation=generation)
        elif code == "agy_held":
            if a["state"] not in TERMINAL_STATES and a["state"] not in ("blocked", "blocked-start"):
                self._set_state(name, "blocked", reason=AGY_CONFIRM_REASON, generation=generation)
        elif code == "agy_refusal_before_prompt":
            if self._set_state(name, "failed", reason=r.message, last_screen=self._last_screen(name), generation=generation):
                self._stop_queue_holder(agent=name)
        elif code in ("agy_error", "agy_refusal"):
            a["prompted"] = True
            if self._set_state(name, "failed", reason=r.message, last_screen=self._last_screen(name), generation=generation):
                self._stop_queue_holder(agent=name)
        elif code == "agent_blocked":
            self._set_state(name, "blocked", reason=r.message, generation=generation)
        elif code == "agent_not_found":
            self._agent_exited(name, generation=generation)
        elif code in HERDR_ERROR_CODES:
            self.log(f"{name}: prompt not delivered, herdr error {code}: {r.message}")
            self._set_reason(name, f"{code}: {r.message}", generation=generation)
        else:
            if self._set_state(name, "failed", reason=f"{code}: {r.message}", last_screen=self._last_screen(name), generation=generation):
                self._stop_queue_holder(agent=name)

    @contextmanager
    def _prompt_transaction(self, name: str, generation: int | None):
        """Keep the original launch guarded through its prompt result."""
        guard = self.status.codex_restart_guard(name) if generation is not None else nullcontext(True)
        with guard as acquired:
            if acquired and generation is not None:
                self.status.save()
            current = self._generation_current(name, generation)
            yield acquired and current

    def _held_by_dialog(self, name: str) -> bool:
        """Whether <name> waits for a confirmation that herdr may not see: a message typed into agy's dialog could
        approve it, so nothing is sent and the agent is blocked."""
        if not self._agy_confirms(name):
            return False
        self.log(f"{name}: {AGY_CONFIRM_REASON}; nothing sent")
        state = self.status.agent(name)["state"]
        if state not in TERMINAL_STATES and state not in ("blocked", "blocked-start"):
            self._set_state(name, "blocked", reason=AGY_CONFIRM_REASON)
        return True

    def _send_review_prompt(self, name: str, *, generation: int | None = None) -> None:
        generation = self._codex_generation(name) if generation is None else generation
        with self._prompt_transaction(name, generation) as current:
            if not current or not self._start_current(name, generation):
                return
            if self._held_by_dialog(name):
                return
            a = self.status.agent(name)
            if a.get("codex_update_pending"):
                return
            text = self._terminal_text(self.run_dir / "prompts" / f"{a['profile']}.md")
            self._apply_prompt_result(name, self._send_agent_prompt(name, text, timeout_ms=PROMPT_TIMEOUT_MS), generation=generation)

    # ----- pool start
    def start_reviewers_pool(self, *, record_tree_hash: bool = True, abort_on_place_error: bool = False) -> dict:
        specs = self.run.get("reviewers") or []
        if not specs:
            raise RunnerError("run.json lists no reviewers")
        if self.status.agents_by_role("reviewer"):
            raise RunnerError("reviewers already started")
        if record_tree_hash:
            try:
                self.status.set("tree_hash_before", gitutil.tree_hash(self.repo))
            except gitutil.GitError as e:
                raise RunnerError(str(e)) from e
            self.status.save()
        self.log(f"start-reviewers layout={self.layout} n={len(specs)}")
        try:
            if self.layout == "tabs":
                placement = self._place_tabs(specs, lambda s: s["profile"])
            else:
                placement = self._place_grid(specs)
                multi_model = len(specs) > 1
                for s in specs:
                    tab, pane, terminal_id = placement[s["name"]]
                    base_label = format_tab_label(
                        self.run_kind,
                        self.run.get("tab_title"),
                        run_id=self.run_id,
                        tab_prefix=self.spec.tab_prefix,
                        role="reviewer",
                        profile=s["profile"],
                        multi_model=multi_model,
                    )
                    self.status.add_agent(
                        s["name"], role="reviewer", profile=s["profile"], kind=s["kind"], state="starting",
                        tab=tab, pane=pane, tab_label=base_label, terminal_id=terminal_id,
                        result_file=str(self.run_dir / "reviews" / f"{s['profile']}.md"),
                    )
                    self._relabel(s["name"], "starting")
        except RunnerError as e:
            if abort_on_place_error:
                msg = str(e)
                suffix = f"Run directory: {self.run_dir}"
                if suffix not in msg:
                    msg = f"{msg}\n{suffix}"
                self.status.set("abort_reason", msg)
                self.status.set_phase("aborted", allowed_phases=self.spec.phases)
                raise RunnerError(msg) from e
            raise
        agy_timed_out = False
        for s in specs:
            timeout = agy.READY_SUBSEQUENT_TIMEOUT_SEC if (s["kind"] == "agy" and agy_timed_out) else agy.READY_TIMEOUT_SEC
            started = self._start_agent(s["name"], s, placement[s["name"]][1], agy_ready_timeout_sec=timeout)
            if s["kind"] == "agy" and self.status.agent(s["name"]).get("agy_state_missing"):
                agy_timed_out = True
            if started and self.status.agent(s["name"])["state"] == "idle":
                self._send_review_prompt(s["name"])
        try:
            self.status.set_phase("reviewing", allowed_phases=self.spec.phases)
        except StatusError as e:
            raise RunnerError(str(e)) from e
        return {"agents": {s["name"]: self._summary(s["name"]) for s in specs}}

    # ----- observation
    def _screen_hash(self, name: str) -> str | None:
        text = self.herdr.agent_read(name, source="visible", lines=SCREEN_LINES)
        if text is None:
            return None
        return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()

    def _observe(self, name: str) -> bool:
        """Refresh one agent's state from herdr. False when herdr could not be asked at all."""
        before = self.status.agent(name)["state"]
        generation = self._codex_generation(name)
        if self._restart_busy(name):
            self._generation_current(name, generation)
            return True
        # Keep this response's startup context through intermediate status adoptions.
        observation = dict(self.status.agent(name)) if generation is not None else None
        r = self.herdr.agent_get(name)
        attempts = 1
        while not r.ok and r.error_code != "agent_not_found" and attempts < OBSERVE_ATTEMPTS:
            self.log(f"{name}: agent get failed ({r.error_code}: {r.message}), retrying")
            self.sleep(self.poll_sec)
            r = self.herdr.agent_get(name)
            attempts += 1
        if not self._generation_current(name, generation, observation=observation):
            return self._observe(name)
        # A live Codex process can outlast a failed or collected reviewer.
        if generation is not None and self.status.agent(name)["state"] in TERMINAL_STATES:
            return True
        if not r.ok:
            if r.error_code == "agent_not_found":
                self._agent_exited(name, generation=generation)
                return True
            # The agent may well be working; only herdr is unreachable. Leave the state alone.
            self.log(f"{name}: could not observe after {attempts} attempts: {r.error_code}: {r.message}")
            self._set_reason(name, f"{r.error_code}: {r.message}", generation=generation)
            if not self._generation_current(name, generation):
                return self._observe(name)
            return False
        info = (r.result or {}).get("agent") or {}
        live = info.get("agent_status")
        if live not in LIVE_STATUSES:
            if before != "unknown":
                self._set_state(name, "unknown", reason=f"unexpected herdr status {live!r}", generation=generation)
            return True
        updating = self._refresh_codex_update(name, info, generation=generation)
        if not self._generation_current(name, generation, observation=observation):
            return self._observe(name)
        if updating and live != "blocked":
            if not self._expire_codex_update(name, generation=generation):
                self._set_state(name, "prompt_stalled", reason="Codex startup update is running", generation=generation)
            return True
        a = self.status.agent(name)
        current = a["state"]
        state = self._agy_state(name)
        if a.get("kind") == "agy" and state is None and not a.get("agy_state_missing"):
            a["agy_state_missing"] = True      # said once per agent
            self.log(f"{name}: no agy state file; going by herdr's status alone")
            self.status.mark_agent(name, generation=generation)
            self.status.save()
        confirms = agy.confirms(state)
        if confirms:
            # agy's dialog is up, whatever herdr sees: herdr does not recognise its file dialog.
            new = "blocked-start" if current == "blocked-start" else "blocked"
        else:
            new = "blocked-start" if (current == "blocked-start" and live == "blocked") else live
            if a.get("reason") == AGY_CONFIRM_REASON:      # set_agent_state keeps a reason it is not given
                a["reason"] = None
                self.status.mark_agent(name, generation=generation)
                self.status.save()
        busy_before = {k: a.get(k) for k in BUSY_FIELDS}
        background = self._background_work(name) if live in QUIET_STATUSES and not confirms else None
        if live not in QUIET_STATUSES and a.get("screen_busy_since") is not None:
            # herdr sees the agent at work again: a stretch of grok's status line alone, which SCREEN_BUSY_LIMIT_SEC
            # bounds, is over; the line's next sighting starts a new one.
            a.update(screen_busy_since=None, screen_busy_logged=False)
        if background is not None:
            new = "working"
            background = self.herdr.mask(background)
        a["background"] = background
        if background != busy_before["background"]:
            if background is not None:
                self.log(f"{name}: herdr reports {live}, kept working: {background}")
            elif confirms:
                self.log(f"{name}: {AGY_CONFIRM_REASON}; its background work is no longer tracked")
            elif live in QUIET_STATUSES:
                self.log(f"{name}: its background work is over")
            else:
                # herdr shows the agent at work or blocked: the runner stops looking, but the command may still run.
                self.log(f"{name}: herdr reports {live}; its background work is no longer tracked")
        confirmed_changed = (new == "working" or confirms) and a.get("prompt_confirmed") is False
        if confirmed_changed:
            a["prompt_confirmed"] = True
        if confirmed_changed or any(a.get(k) != v for k, v in busy_before.items()):
            self.status.mark_agent(name, generation=generation)
            if new == current:
                self.status.save()
        if new != current:
            self._set_state(name, new, reason=AGY_CONFIRM_REASON if confirms else None, generation=generation)
        elif confirms and a.get("reason") != AGY_CONFIRM_REASON:
            # herdr saw the dialog first: the state stands, and the reason now says what the agent waits for.
            self._set_reason(name, AGY_CONFIRM_REASON, generation=generation)
        return True

    def _agy_state(self, name: str) -> dict | None:
        """What the sensor last wrote for an agy agent; None for another kind, or without a usable state file."""
        if self.status.agent(name).get("kind") != "agy":
            return None
        return agy.read_state(self.run_dir, name)

    def _agy_confirms(self, name: str) -> bool:
        return agy.confirms(self._agy_state(name))

    def _background_work(self, name: str) -> str | None:
        """What <name> still waits for while herdr reports it idle, done or unknown, or None: its command in the build queue
        (the run's wrapper registry); for grok, its background task or subagent (the status line above its input);
        for agy, its background tasks, subagents, queued prompts or unfinished turn (the sensor's state); or work that
        ended less than BUSY_GRACE_SEC ago. Records in the agent's entry when it last saw such work."""
        a = self.status.agent(name)
        now = self.wall_clock()
        wrappers = [w for w in exclusive.live_wrappers(self.run_dir) if w.get("agent") == name]
        if wrappers:
            w = next((w for w in wrappers if w.get("phase") == "running"), wrappers[0])
            a.update(busy_seen_at=now, screen_busy_since=None, screen_busy_logged=False)
            if w.get("phase") == "running":
                return f"running its command: {w.get('command')}"
            return f"waiting for its turn in the build queue: {w.get('command')}"
        line = None       # what a signal the runner cannot verify names: grok's status line or agy's state
        said = None       # the same, as the log says it once the signal has run past its limit
        unread = False
        if a.get("kind") == "grok":
            screen = self.herdr.agent_read(name, source="visible", lines=SCREEN_LINES)
            unread = screen is None
            found = grok_background(screen) if screen is not None else None
            if found is not None:
                line, said = f"grok: {found}", f'grok has shown "{found}"'
        elif a.get("kind") == "agy":
            state = self._agy_state(name)
            unread = state is None
            line = agy.busy_line(state) if state is not None else None
            if line is not None:
                said = f'agy has reported "{line}"'
        if line is None:
            # A screen or a state that could not be read tells nothing of the work: its stretch neither ends nor
            # starts again.
            if not unread:
                a.update(screen_busy_since=None, screen_busy_logged=False)
        else:
            since = a.get("screen_busy_since")
            if since is None:
                a["screen_busy_since"] = since = now
            if now - since <= SCREEN_BUSY_LIMIT_SEC:
                a["busy_seen_at"] = now
                return line
            if not a.get("screen_busy_logged"):
                a["screen_busy_logged"] = True
                self.log(f"{name}: {said} for {SCREEN_BUSY_LIMIT_SEC // 60} minutes without a build-queue command;"
                         " going by herdr's status")
            # The runner stops trusting the signal, but nothing ended: no grace comes from this stretch.
            a["busy_seen_at"] = None
            return None
        seen = a.get("busy_seen_at")
        if seen is not None and now - seen < BUSY_GRACE_SEC:
            return "its background work ended moments ago"
        return None

    def _matches_session(self, environ: Mapping[str, str]) -> bool:
        """Whether <environ> proves the caller is in the exact herdr session recorded in run.json.
        Unlike _check_session (which allows legacy runs without a recorded session for close),
        read-only live status overlays require an explicit matching herdr_socket_path or herdr_session."""
        return matches_herdr_session(self.run, environ)

    def live_agent_view(self, name: str, environ: Mapping[str, str]) -> dict | None:
        """Strictly read-only live state overlay for <name> in the same herdr session.

        Returns None only when the caller is outside the run's herdr session (or run.json
        recorded neither herdr_socket_path nor herdr_session) or when the run has no agent
        named <name>. On any other herdr error, returns an `unknown` view. Never writes
        status.json, never writes runner.log, never renames tabs/panes, and never stops
        queue holders.
        """
        if not self._matches_session(environ):
            return None
        a = (self.status.data.get("agents") or {}).get(name)
        if not isinstance(a, dict):
            return None
        prev_log = self.herdr.log
        prev_pool_log = self.log
        self.herdr.log = lambda line: None
        self.log = lambda line: None
        try:
            r = self.herdr.agent_get(name)
            if not r.ok:
                if r.error_code != "agent_not_found":
                    return {"state": "unknown", "reason": f"{r.error_code}: {r.message}", "background": None}
                pane = a.get("pane")
                if isinstance(pane, str) and pane:
                    owner_verdict = self._check_agent_pane(a)
                    if owner_verdict in ("gone", "foreign"):
                        return {"state": "gone", "reason": "agent exited", "background": None}
                    if owner_verdict != "ours":
                        return {"state": "unknown", "reason": owner_verdict, "background": None}
                    pr = self.herdr.agent_get(pane)
                    if pr.ok:
                        pinfo = (pr.result or {}).get("agent")
                        plive = pinfo.get("agent_status") if isinstance(pinfo, Mapping) else None
                        pstate = plive if plive in LIVE_STATUSES else "unknown"
                        return {"state": pstate, "reason": ANOTHER_AGENT_REASON, "background": None}
                    if pr.error_code != "agent_not_found":
                        return {"state": "unknown", "reason": f"{pr.error_code}: {pr.message}", "background": None}
                return {"state": "gone", "reason": "agent exited", "background": None}
            info = (r.result or {}).get("agent") or {}
            live = info.get("agent_status")
            if live not in LIVE_STATUSES:
                return {"state": "unknown", "reason": f"unexpected herdr status {live!r}", "background": None}
            kind = a.get("kind")
            agy_state = agy.read_state(self.run_dir, name) if kind == "agy" else None
            if agy.confirms(agy_state):
                state = "blocked-start" if a.get("state") == "blocked-start" else "blocked"
                return {"state": state, "reason": AGY_CONFIRM_REASON, "background": None}
            if live in QUIET_STATUSES:
                bg: str | None = None
                wrappers = [w for w in exclusive.live_wrappers(self.run_dir) if w.get("agent") == name]
                if wrappers:
                    w = next((w for w in wrappers if w.get("phase") == "running"), wrappers[0])
                    if w.get("phase") == "running":
                        bg = f"running its command: {w.get('command')}"
                    else:
                        bg = f"waiting for its turn in the build queue: {w.get('command')}"
                elif kind == "grok":
                    screen = self.herdr.agent_read(name, source="visible", lines=SCREEN_LINES)
                    found = grok_background(screen) if screen is not None else None
                    if found is not None:
                        bg = f"grok: {found}"
                elif kind == "agy" and agy_state is not None:
                    bg = agy.busy_line(agy_state)
                if bg is not None:
                    return {"state": "working", "reason": None, "background": self.herdr.mask(bg)}
            state = "blocked-start" if (a.get("state") == "blocked-start" and live == "blocked") else live
            reason = a.get("reason") if state in ("blocked", "blocked-start") and a.get("reason") != AGY_CONFIRM_REASON else None
            return {"state": state, "reason": reason, "background": None}
        finally:
            self.herdr.log = prev_log
            self.log = prev_pool_log

    def _pending(self, names: list[str]) -> list[str]:
        pending = []
        for n in names:
            a = self.status.agent(n)
            if (a["state"] not in TERMINAL_STATES
                    and (STATE_CLASS.get(a["state"], "unknown") in PENDING_CLASSES
                         or a.get("codex_update_pending") or self._restart_busy(n))):
                pending.append(n)
        return pending

    def wait(self, agent: str | None = None, checkin_sec: float | None = None) -> dict:
        if agent:
            self._agent(agent)
            names = [agent]
        else:
            names = list(self.status.agents_by_role("reviewer"))
        if not names:
            raise RunnerError("no agents to wait for")
        baseline = {n: self.status.agent(n).get("screen_hash") for n in names}
        checkin = float(self.run.get("checkin_sec") or 300) if checkin_sec is None else float(checkin_sec)
        start = self.clock()
        reason = "settled"
        while True:
            live = [n for n in names if self.status.agent(n)["state"] not in TERMINAL_STATES]
            if not live:
                reason = "settled"
                break
            changed = []
            unobserved = []
            for n in live:
                before = self.status.agent(n)["state"]
                if not self._observe(n):
                    unobserved.append(n)
                    continue
                if STATE_CLASS.get(self.status.agent(n)["state"], "unknown") != STATE_CLASS.get(before, "unknown"):
                    changed.append(n)
            if len(unobserved) == len(live):
                why = self.status.agent(unobserved[0]).get("reason") or "no reason reported"
                raise RunnerError(f"herdr is not answering: could not observe any agent ({why})")
            if changed:
                reason = "state_change"
                break
            pending = self._pending(names)
            if any(STATE_CLASS.get(self.status.agent(n)["state"], "unknown") == "blocked" for n in pending):
                reason = "blocked"
                break
            if not pending:
                reason = "settled"
                break
            if self.clock() - start >= checkin:
                reason = "checkin"
                break
            self.sleep(self.poll_sec)
        generations = {n: self._codex_generation(n) for n in names}
        for n in names:
            a = self.status.agent(n)
            current = a.get("screen_hash") if a["state"] in TERMINAL_STATES else self._screen_hash(n)
            if current is not None:
                a["screen_hash"] = current
                self.status.mark_agent(n, generation=generations[n])
        self.status.save()
        agents = {}
        for n in names:
            if not self._generation_current(n, generations[n]):
                self._observe(n)
            a = self.status.agent(n)
            current = a.get("screen_hash")
            agents[n] = {
                "state": a["state"],
                "since_sec": self.status.since_sec(n),
                "result_ok": bool(a.get("result_ok")),
                "screen_changed": current is not None and current != baseline[n],
                "reason": a.get("reason"),
                "background": a.get("background"),
                "codex_update_pending": bool(a.get("codex_update_pending")),
                "update_restarts": int(a.get("update_restarts", 0)),
            }
            if a["state"] not in TERMINAL_STATES and self._restart_busy(n):
                agents[n]["codex_restart_pending"] = True
        pending = self._pending(names)
        return {"reason": reason, "agents": agents, "pending": pending, "settled": not pending}

    def prompt(self, name: str, file: str | None = None, retry: bool = False) -> dict:
        self._agent(name)
        generation = self._codex_generation(name)
        with self._prompt_transaction(name, generation) as current:
            if not current:
                out = {"name": name, **self._summary(name)}
                if self._restart_busy(name):
                    out["codex_restart_pending"] = True
                return out
            return self._prompt_current(name, file, retry, generation)

    def _prompt_current(self, name: str, file: str | None, retry: bool, generation: int | None) -> dict:
        a = self._agent(name)
        if not self._generation_current(name, generation):
            self._observe(name)
            return {"name": name, **self._summary(name)}
        state = a["state"]
        if state in PROMPT_REFUSED_STATES:
            raise RunnerError(
                f"{name} is collected ({a['result_file']}); re-prompting would discard that review"
                " — use run fail if it must leave the run"
            )
        if self._restart_busy(name):
            return {"name": name, **self._summary(name), "codex_restart_pending": True}
        if self._held_by_dialog(name):
            # `held` says nothing was sent also for a finished agent, whose state and reason stay as they were.
            return {"name": name, **self._summary(name), "held": AGY_CONFIRM_REASON}
        if state in TERMINAL_STATES:
            self.log(f"{name}: prompted while {state} (manual revival)")
        if file:
            text = self._terminal_text(self._prompt_file(file))
        elif a.get("role") == "fixer":
            raise RunnerError("the fixer takes its task from a file: run prompt <fixer> --file <task.md>")
        elif a.get("role") == "delegate":
            text = self._terminal_text(self._prompt_file(self.run_dir / "handoff.md"))
        else:
            text = self._terminal_text(self._prompt_file(self.run_dir / "prompts" / f"{a['profile']}.md"))
        exited = False
        if state in TERMINAL_STATES and a.get("kind") == "codex" and a.get("role") == "reviewer":
            self._close_codex_startup(name, generation=generation)
        elif a.get("codex_startup_pending"):
            observed = self.herdr.agent_get(name)
            if not self._generation_current(name, generation):
                self._observe(name)
                return {"name": name, **self._summary(name)}
            if observed.ok:
                self._refresh_codex_update(name, (observed.result or {}).get("agent"), generation=generation)
            elif observed.error_code == "agent_not_found":
                exited = True
            if not self._generation_current(name, generation):
                self._observe(name)
                return {"name": name, **self._summary(name)}
            if not exited and a.get("codex_update_pending"):
                return {"name": name, **self._summary(name)}
        if not self._generation_current(name, generation):
            self._observe(name)
            return {"name": name, **self._summary(name)}
        if exited:
            if retry:
                a["retries"] = int(a.get("retries", 0)) + 1
                self.status.mark_agent(name, generation=generation)
            self._agent_exited(name, generation=generation)
        else:
            revive_terminal = state in TERMINAL_STATES
            r = self._send_agent_prompt(
                name,
                text,
                timeout_ms=PROMPT_TIMEOUT_MS,
                revive_terminal=revive_terminal,
            )
            self._apply_prompt_result(
                name,
                r,
                generation=generation,
                revive_terminal=revive_terminal,
                spend_retry=retry and r.error_code not in ("agy_held", "agy_refusal_before_prompt"),
            )
            if r.error_code == "agy_held":
                return {"name": name, **self._summary(name), "held": AGY_CONFIRM_REASON}
        return {"name": name, **self._summary(name)}

    def fail(self, name: str, reason: str) -> dict:
        self._agent(name)
        if not self._set_state(name, "failed", reason=reason, last_screen=self._last_screen(name)):
            raise RunnerError(f"{name} changed while failing; current state: {self.status.agent(name)['state']}; run fail again")
        out = {"name": name, "state": "failed"}
        stopped = self._stop_queue_holder(agent=name)
        if stopped:
            out["exclusive_stopped"] = stopped
        return out

    def notify(self, title: str, body: str | None = None, sound: str | None = None, *, relabel_orch: bool = True) -> dict:
        r = self.herdr.notification_show(title, body, sound)
        # A missing notification backend must not hide the fact that the run waits for a human.
        if sound == "request":
            self.status.set("waiting_for_user", True)
            if relabel_orch:
                self._relabel_orch(" ❓")
        self.status.save()
        if not r.ok:
            return {"shown": False, "reason": r.error_code}
        result = r.result or {}
        return {"shown": bool(result.get("shown")), "reason": result.get("reason")}

    def phase(self, name: str) -> dict:
        if name == "finished":
            raise RunnerError("use run finish, not run phase finished")
        if name == "aborted":
            raise RunnerError("'aborted' is set by launch when a run cannot start, not by run phase")
        if name not in self.spec.phases:
            raise RunnerError(f"unknown phase '{name}' for {self.run_kind} run (allowed: {', '.join(self.spec.phases)})")
        self.status.set("waiting_for_user", False)
        try:
            self.status.set_phase(name, allowed_phases=self.spec.phases)
        except StatusError as e:
            raise RunnerError(str(e)) from e
        self._relabel_orch("")
        return {"phase": name}

    def autodecide(self) -> dict:
        """Switch the run to automatic decisions. One-way, idempotent."""
        data = self.status.data
        was = bool(data.get("autodecide"))
        if not was:
            self.status.set("autodecide", True)
            self.status.set("autodecide_switched_at", now_iso())
        self.status.set("waiting_for_user", False)
        self._relabel_orch("")
        self.status.save()
        out = {"autodecide": True, "was": was, "switched_at": data.get("autodecide_switched_at")}
        orch = data.get("orchestrator") or {}
        if orch.get("kind") == "agy" and agy.confirms(agy.read_state(self.run_dir, orch.get("name") or "")):
            # The auto-decide skill then types nothing into the orchestrator's dialog; the mode is recorded.
            out["orchestrator_confirm"] = True
        return out

    # ----- collect
    def _drift_status(self) -> str:
        """The `git status --short` lines that were not there at launch, then, marked, the lines of the launch
        whose path no line shows now: what was uncommitted then is the owner's own work, listed in
        uncommitted.txt, and a path of it that no longer shows is that work reverted, stashed or committed. A
        run from before `uncommitted` was recorded gets the whole status."""
        before = self.run.get("uncommitted")
        if not isinstance(before, list):
            return gitutil.status_short(self.repo)
        now = gitutil.status_lines(self.repo)
        known = set(before)
        paths = {p for line in now for p in gitutil.status_paths(line)}
        lines = [line for line in now if line not in known]
        # A path whose status code alone changed, staged since launch say, lost nothing: it shows by its new
        # line only. A rename of the launch goes by its new path.
        lines += [DRIFT_GONE + line for line in before if not still_listed(gitutil.status_paths(line)[-1], paths)]
        return "".join(f"{line}\n" for line in lines) if lines else DRIFT_NOTHING_NEW_OR_GONE + "\n"

    def _check_drift(self) -> bool:
        data = self.status.data
        if data.get("phase") != "reviewing" or not data.get("tree_hash_before"):
            return bool(data.get("drift"))
        try:
            current = gitutil.tree_hash(self.repo)
            if current != data["tree_hash_before"]:
                self.status.set("drift", True)
                self.status.set("drift_status", self._drift_status())
        except gitutil.GitError as e:
            raise RunnerError(str(e)) from e
        return bool(data.get("drift"))

    def collect_reviewers(self, *, template_name: str = "reviewer.md", check_drift: bool = True) -> dict:
        collected: list[str] = []
        pending: list[str] = []
        failed: dict[str, str] = {}
        for n in list(self.status.agents_by_role("reviewer")):
            a = self.status.agent(n)
            generation = self._codex_generation(n)
            if not self._generation_current(n, generation):
                self._observe(n)
                a = self.status.agent(n)
                generation = self._codex_generation(n)
            if a["state"] not in TERMINAL_STATES and self._restart_busy(n):
                pending.append(n)
                continue
            if a.get("codex_update_pending") and a["state"] not in TERMINAL_STATES:
                self._observe(n)
                a = self.status.agent(n)
                generation = self._codex_generation(n)
                if a["state"] == "failed":
                    failed[n] = a.get("reason") or "failed"
                    continue
            if a["state"] in QUIET_STATUSES and not a.get("codex_update_pending"):
                # A fresh look before anything is decided: herdr may report an agent idle, done or unknown while it
                # waits for its own background work, when even a valid file may be a draft, and the state the last
                # `wait` stored may be old. An agent that left the run meanwhile goes the way of `failed` and `gone`.
                if not self._observe(n):
                    pending.append(n)
                    continue
                a = self.status.agent(n)
                generation = self._codex_generation(n)
            st = a["state"]
            if st == "collected":
                collected.append(n)
                continue
            if st in ("failed", "gone"):
                ok, why = check_review_file(Path(a["result_file"]), template_name=template_name) if a.get("result_file") else (False, st)
                if ok:
                    a["result_ok"] = True
                    if self._set_state(n, "collected", generation=generation):
                        self._stop_queue_holder(agent=n)
                        collected.append(n)
                    else:
                        pending.append(n)
                    continue
                failed[n] = a.get("reason") or st
                continue
            if a.get("codex_update_pending"):
                pending.append(n)
                continue
            if st in ("idle", "done", "unknown"):
                ok, why = check_review_file(Path(a["result_file"]), template_name=template_name)
                if ok:
                    a["result_ok"] = True
                    if self._set_state(n, "collected", generation=generation):
                        self._stop_queue_holder(agent=n)
                        collected.append(n)
                    else:
                        pending.append(n)
                    continue
                if st == "unknown":
                    pending.append(n)
                    continue
                if not a.get("prompted"):
                    self._send_review_prompt(n, generation=generation)
                    if self.status.agent(n)["state"] in TERMINAL_STATES:
                        failed[n] = self.status.agent(n).get("reason") or self.status.agent(n)["state"]
                    else:
                        pending.append(n)
                    continue
                # collect's own quota: `prompt --retry` spends `retries`, not this one.
                if int(a.get("collect_retries", 0)) == 0:
                    with self._prompt_transaction(n, generation) as current:
                        if not current:
                            pending.append(n)
                            continue
                        a = self.status.agent(n)
                        if (a["state"] not in ("idle", "done") or a.get("codex_update_pending")
                                or int(a.get("collect_retries", 0)) != 0):
                            pending.append(n)
                            continue
                        if self._held_by_dialog(n):
                            pending.append(n)
                            continue
                        prompt = str(self.run_dir / "prompts" / f"{a['profile']}.md")
                        r = self._send_agent_prompt(n, retry_text(a["result_file"], why, prompt), timeout_ms=PROMPT_TIMEOUT_MS)
                        self._apply_prompt_result(
                            n,
                            r,
                            generation=generation,
                            spend_collect_retry=r.error_code not in ("agy_held", "agy_refusal_before_prompt"),
                        )
                    if self.status.agent(n)["state"] in TERMINAL_STATES:
                        failed[n] = self.status.agent(n).get("reason") or self.status.agent(n)["state"]
                    else:
                        pending.append(n)
                    continue
                reason = f"no valid review file: {why}"
                if self._set_state(n, "failed", reason=reason, last_screen=self._last_screen(n), generation=generation):
                    self._stop_queue_holder(agent=n)
                    failed[n] = reason
                else:
                    pending.append(n)
                continue
            pending.append(n)
        drift = self._check_drift() if check_drift else False
        self.status.save()
        return {
            "collected": collected,
            "pending": pending,
            "failed": failed,
            "drift": drift,
            "drift_status": self.status.data.get("drift_status", "") if check_drift else "",
        }

    # ----- the build queue
    def _stop_queue_holder(self, agent: str | None = None) -> str | None:
        """Stop a heavy command of this run (of <agent>, when given) that still holds the machine's build queue: a
        failed reviewer's build, or a background command a CLI kept alive, would hold it up to its --timeout."""
        return exclusive.stop_holder(exclusive.runs_dir_of(self.run_dir), self.run_id, agent,
                                     clock=self.clock, sleep=self.sleep, log=self.log)

    # ----- finish helpers
    def _log_commits(self) -> list[str] | None:
        """The hashes of the commits made since the run was launched, while HEAD is on the branch of the launch and
        that branch still holds the HEAD of the launch. None, with the reason in runner.log, when git cannot tell
        them, and `finish` records the orchestrator's --commits: git could not be asked, for the branch or for the
        commits; HEAD is on another branch than the `branch` of run.json, switched to during the run, and
        `<head>..HEAD` would hold every commit that branch has of its own, even when its tip descends from the HEAD
        of the launch; or the branch was rewritten during the run (a rebase, an amend, a reset), and `<head>..HEAD`
        would hold the rewritten commits of the branch and the base's. The branch is compared first. A launch on a
        detached HEAD recorded `HEAD`, as `git rev-parse --abbrev-ref HEAD` names it: while HEAD stays detached,
        the ancestor check alone decides."""
        since = self.run.get("head") or self.run.get("merge_base")      # a run made before `head` existed
        branch = self.run.get("branch")
        if not since or not branch:
            return None
        fallback = "recording no commits" if self.run_kind == "delegate" else "recording the orchestrator's --commits"
        try:
            now = gitutil.current_branch(self.repo)
            if now != branch:
                self.log(f"finish: the branch was switched during the run (launched on {branch}, now on {now}); {fallback}")
                return None
            if not gitutil.is_ancestor(self.repo, since):
                self.log(f"finish: the branch was rewritten or switched during the run ({since} is no longer an ancestor of HEAD); {fallback}")
                return None
            return gitutil.commit_hashes(self.repo, f"{since}..HEAD")
        except gitutil.GitError as e:
            self.log(f"finish: cannot read the commit list from git: {e}")
            return None

    def _remove_scratch(self) -> None:
        """The reviewers' experiments may hold a whole copy of the repository: they end with the run."""
        scratch = self.run_dir / "scratch"
        if not scratch.exists():
            return
        try:
            if scratch.is_symlink():                      # os.walk would follow it into a target that is not ours
                scratch.unlink()
                self.log("finish: scratch/ was a symlink; removed the link, not its target")
                return
            for root, dirs, _ in os.walk(scratch):
                for d in dirs:
                    path = os.path.join(root, d)
                    if not os.path.islink(path):          # never chmod through a link out of scratch/
                        try:
                            os.chmod(path, stat.S_IRWXU)
                        except OSError as e:
                            self.log(f"finish: cannot make {path} writable: {e}")
            shutil.rmtree(scratch)
            self.log("finish: removed scratch/")
        except OSError as e:
            self.log(f"finish: cannot remove {scratch}: {e}")

    # ----- close
    def _agent_targets(self) -> list[tuple[str, bool]]:
        """(id, is_tab) for every agent's own tab (layout tabs) or pane (layout grid)."""
        targets: list[tuple[str, bool]] = []
        for a in self.status.data["agents"].values():
            if self.layout == "tabs" and a.get("tab"):
                targets.append((a["tab"], True))
            elif a.get("pane"):
                targets.append((a["pane"], False))
        return targets

    def _tab_entries(self, tab: str) -> list[dict]:
        entries: list[dict] = []
        orch = self.status.data.get("orchestrator")
        if isinstance(orch, dict) and orch.get("tab") == tab:
            entries.append(orch)
        agents = self.status.data.get("agents")
        if isinstance(agents, dict):
            for a in agents.values():
                if isinstance(a, dict) and a.get("tab") == tab:
                    entries.append(a)
        return entries

    def _check_pane(self, tab: str, pane: str, expected_tid: str, who: str, what: str) -> str:
        """Judge one recorded <pane> of <tab>: "ours" while it is still in <tab> with its recorded terminal_id or a
        new one that no other run recorded (restored after a herdr restart); "foreign" when the pane is missing, moved
        to another tab, or holds a terminal_id recorded by another run; otherwise an error text."""
        pr = self.herdr.pane_get(pane)
        if not pr.ok:
            if not_found(pr):
                self.log(f"{who}: {pane} is no longer in {tab}")
                return "foreign"
            return f"{pr.error_code}: {pr.message}"
        pane_info = (pr.result or {}).get("pane")
        if not isinstance(pane_info, dict):
            return f"unexpected `pane get` response: {(pr.text or '')[:300]}"
        pane_tab = pane_info.get("tab_id")
        if not isinstance(pane_tab, str) or not pane_tab:
            return f"unexpected `pane get` response: {(pr.text or '')[:300]}"
        if pane_tab != tab:
            self.log(f"{who}: {pane} is now in {pane_tab}, not in {tab}; {what}")
            return "foreign"
        live_tid = pane_info.get("terminal_id")
        if not isinstance(live_tid, str) or not live_tid:
            return f"unexpected `pane get` response: {(pr.text or '')[:300]}"
        if live_tid == expected_tid:
            return "ours"
        try:
            owner = terminal_owner(exclusive.runs_dir_of(self.run_dir), live_tid, but=self.run_dir)
        except OSError as e:
            return f"cannot look for the owner of {live_tid}: {e}"
        if owner is not None:
            self.log(
                f"{who}: {tab} ({pane}) now has terminal_id {live_tid!r} of run {owner.name} "
                f"(expected {expected_tid!r}), not a tab of this run; {what}"
            )
            return "foreign"
        self.log(
            f"{who}: {tab} ({pane}) has terminal_id {live_tid!r} instead of {expected_tid!r}, "
            f"and no other run recorded it: herdr restored the tab after a restart"
        )
        return "ours"

    def _check_tab_label(self, tab: str, expected_base: str | None, who: str, what: str) -> str:
        """Check <tab> exists and still carries this run's label: "ours", "gone", "foreign", or an error text."""
        r = self.herdr.tab_get(tab)
        if not r.ok:
            return "gone" if not_found(r) else f"{r.error_code}: {r.message}"
        info = (r.result or {}).get("tab")
        if not isinstance(info, dict):
            return f"unexpected `tab get` response: {(r.text or '')[:300]}"
        label = info.get("label")
        if expected_base:
            label_ok = isinstance(label, str) and label in {expected_base + s for s in KNOWN_TAB_SUFFIXES}
        else:
            label_ok = isinstance(label, str) and label.startswith(f"{self.spec.tab_prefix}-{self.run_id}:")
        if not label_ok:
            self.log(f"{who}: {tab} is now labelled {label!r}, not a tab of this run; {what}")
            return "foreign"
        return "ours"

    def _check_agent_pane(self, a: Mapping) -> str:
        """Whether agent <a>'s recorded tab and pane still belong to this run: "ours", "gone", "foreign", or an error text."""
        tab = a.get("tab")
        pane = a.get("pane")
        if not (isinstance(tab, str) and tab and isinstance(pane, str) and pane):
            return "foreign"
        entries = self._tab_entries(tab)
        tab_entry = entries[0] if entries else a
        raw_base = tab_entry.get("tab_label")
        expected_base = raw_base if isinstance(raw_base, str) and raw_base else None
        verdict = self._check_tab_label(tab, expected_base, "status", "ignored")
        if verdict != "ours":
            return verdict
        raw_tid = a.get("terminal_id")
        expected_tid = raw_tid if isinstance(raw_tid, str) and raw_tid else None
        if not expected_tid:
            return "ours"
        return self._check_pane(tab, pane, expected_tid, "status", "ignored")

    def _check_tab(self, tab: str, who: str, *, what: str = "left open") -> str:
        """What herdr says of <tab>: "ours" while it still shows this run's label and holds at least one recorded
        pane of this run whose terminal_id is its own or unowned by any other run (or by label alone for legacy runs
        without pane/terminal_id); "gone" only when herdr no longer has the tab; "foreign" when the tab was renamed,
        holds no pane of this run, or its pane now carries another run's terminal_id, which stays open; otherwise why
        herdr could not tell."""
        entries = self._tab_entries(tab)
        entry = entries[0] if entries else {}
        raw_base = entry.get("tab_label")
        expected_base = raw_base if isinstance(raw_base, str) and raw_base else None
        raw_pane = entry.get("pane")
        expected_pane = raw_pane if isinstance(raw_pane, str) and raw_pane else None
        raw_tid = entry.get("terminal_id")
        expected_tid = raw_tid if isinstance(raw_tid, str) and raw_tid else None

        label_verdict = self._check_tab_label(tab, expected_base, who, what)
        if label_verdict != "ours":
            return label_verdict

        if not (expected_tid and expected_pane):
            return "ours"

        first_error: str | None = None
        for item in entries:
            item_pane = item.get("pane")
            pane = item_pane if isinstance(item_pane, str) and item_pane else None
            item_tid = item.get("terminal_id")
            tid = item_tid if isinstance(item_tid, str) and item_tid else None
            if not (pane and tid):
                continue
            verdict = self._check_pane(tab, pane, tid, who, what)
            if verdict == "ours":
                return "ours"
            if verdict != "foreign" and first_error is None:
                first_error = verdict
        if first_error is not None:
            return first_error
        self.log(f"{who}: {tab} holds no pane of this run; {what}")
        return "foreign"

    def _close_all(self, targets: list[tuple[str, bool]], who: str) -> tuple[list[str], list[str], list[str], dict[str, str]]:
        """Close each target: (closed, already closed, left open, failed with the reason). A tab is closed only
        while it is still this run's: one whose ID now names someone else's tab is left open, and that is no
        failure. A pane of the grid layout lives inside the orchestrator's tab."""
        closed: list[str] = []
        gone: list[str] = []
        left_open: list[str] = []
        failed: dict[str, str] = {}
        for ident, is_tab in targets:
            if is_tab:
                verdict = self._check_tab(ident, who)
                if verdict == "gone":
                    gone.append(ident)
                    continue
                if verdict == "foreign":
                    left_open.append(ident)
                    continue
                if verdict != "ours":
                    failed[ident] = verdict
                    self.log(f"{who}: cannot check {ident}: {verdict}")
                    continue
            r = self.herdr.tab_close(ident) if is_tab else self.herdr.pane_close(ident)
            if r.ok:
                closed.append(ident)
            elif not_found(r):
                gone.append(ident)
            else:
                failed[ident] = f"{r.error_code}: {r.message}"
                self.log(f"{who}: close {ident} failed: {r.error_code}: {r.message}")
        return closed, gone, left_open, failed

    def _check_session(self, environ: Mapping[str, str]) -> None:
        """Refuse a caller outside the herdr session the run was launched in: tab IDs such as `w1:t2` are
        per server, so from there they name that session's tabs. A caller that names no session could be
        talking to any of them. A run launched before the session was recorded is not checked."""
        socket, session = self.run.get("herdr_socket_path"), self.run.get("herdr_session")
        if socket:
            same = environ.get("HERDR_SOCKET_PATH") == socket
        elif session:
            same = environ.get("HERDR_SESSION") == session
        else:
            return
        if not same:
            raise RunnerError(f"run {self.run_id} was started in herdr session '{session or socket}'; run close from a pane of that session")

    def _retire_closed_agents(self, shut: set[str]) -> str | None:
        """After a close --force that left a tab open the run stays in progress, but an agent whose own tab is in
        <shut>, closed by it or before it, went with that tab. It becomes `gone`, its tab left alone since it is no
        longer there, so a wrapper it left runs nothing more (exclusive._taken_off); then such a wrapper that took the
        queue while the tabs closed is stopped. What was stopped, or None."""
        names = [name for name, a in self.status.data["agents"].items()
                 if self.layout == "tabs" and a.get("tab") in shut and a.get("state") not in TERMINAL_STATES]
        for name in names:
            a = self.status.agent(name)
            for key in BUSY_FIELDS:
                a.pop(key, None)
            self.status.set_agent_state(name, "gone", reason="its tab was closed by close --force")
            self.log(f"close --force: {name} is gone with its tab")
        stopped = None
        for name in names:         # every one is gone first: a wrapper that takes the queue a stop frees runs nothing
            stopped = self._stop_queue_holder(agent=name) or stopped
        return stopped

    def close(self, force: bool = False, environ: Mapping[str, str] | None = None) -> dict:
        """Close every tab and pane the run opened. A run in progress is refused unless forced.
        <environ> is the caller's environment: its herdr session must be the run's."""
        environ = {} if environ is None else environ
        self._check_session(environ)
        phase = self.status.data.get("phase")
        if phase not in self.spec.closable_phases and not force:
            raise RunnerError(f"run {self.run_id} is still in phase {phase}; closing its tabs stops its agents — pass --force")
        stopped = self._stop_queue_holder()          # a CLI's background command can outlive its tab
        late: str | None = None                      # what close --force stops once the tabs are closed
        closed: list[str] = []
        gone: list[str] = []
        left_open: list[str] = []
        failed: dict[str, str] = {}

        def close_these(targets: list[tuple[str, bool]]) -> None:
            c, g, o, f = self._close_all(targets, "close")
            closed.extend(c)
            gone.extend(g)
            left_open.extend(o)
            failed.update(f)

        # Typed in one of the run's own tabs (the orchestrator's has HERDR_REVIEW_RUN set), close ends in
        # that tab's closing: herdr kills the caller with it. So that tab goes last, once the rest is saved.
        own_tab = environ.get("HERDR_TAB_ID")
        own: list[tuple[str, bool]] = []
        # The orchestrator's tab first: while the others close, half a second each, a live orchestrator
        # could still finish the run or start the fixer, whose tab no list taken before would hold.
        orch = (self.status.data.get("orchestrator") or {}).get("tab")
        first = [(orch, True)] if orch else []
        own += [t for t in first if t[0] == own_tab]
        first = [t for t in first if t[0] != own_tab]
        close_these(first)
        handled = {ident for ident, _ in first + own}
        rounds = 0
        while True:
            # What it did meanwhile is on disk: a fixer it started is among the agents there, and so is a phase
            # it set. It can start the fixer while any tab closes, so every round of closes ends in a read.
            self._reload()
            # In the grid layout every agent is a pane of the orchestrator's tab: closing that tab closes them all.
            agents = self._agent_targets() if self.layout == "tabs" else []
            new = [t for t in agents if t[0] not in handled]
            if not new:
                break
            handled.update(ident for ident, _ in new)
            own += [t for t in new if t[0] == own_tab]
            others = [t for t in new if t[0] != own_tab]
            if rounds == CLOSE_ROUNDS:
                failed.update((ident, "opened while close ran; not closed") for ident, _ in others)
                break
            rounds += 1
            close_these(others)
        # The last read decides: a `run finish` that landed while a tab closed stays finished.
        phase = self.status.data.get("phase")
        if force and phase not in self.spec.closable_phases:
            if failed:
                # An agent whose tab did not close may still be working: the run keeps its phase and its
                # scratch/, so a later launch still warns about it and another close --force can finish the job.
                self.log(f"close --force: {len(failed)} of {len(closed) + len(gone) + len(left_open) + len(failed)} did not close; the run stays in phase {phase}")
                late = self._retire_closed_agents(set(closed) | set(gone))
            else:
                # Its agents are gone: the run ends here, and no later launch may count it as unfinished.
                # The caller's own tab does not count: the user is at a shell there, not an agent.
                self.status.set("abort_reason", "closed with --force")
                self.status.set("waiting_for_user", False)
                self.status.set_phase("aborted", allowed_phases=self.spec.phases)
                # While the tabs closed the run was not over yet: a wrapper of it that waited for its turn may have
                # taken the queue the first stop freed. The phase now turns away every later one. This stop is
                # reported as exclusive_stopped_while_closing, beside the first one.
                late = self._stop_queue_holder()
                self._remove_scratch()
        # Record closed_at only when no tab failed to close; save before closing our own tab because herdr
        # kills the caller with it, and clear closed_at again if closing our own tab fails instead.
        prev_closed_at = self.status.data.get("closed_at")
        wrote_closed_at = not failed
        if wrote_closed_at:
            self.status.set("closed_at", now_iso())
        self.status.save()
        close_these(own)
        if wrote_closed_at and failed:
            self.status.set("closed_at", prev_closed_at)
            self.status.save()
        result = {"closed": closed, "already_closed": gone, "left_open": left_open, "failed": failed}
        if stopped:
            result["exclusive_stopped"] = stopped
        if late:
            result["exclusive_stopped_while_closing"] = late
        return result
