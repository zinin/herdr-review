"""The `run …` subcommands the code-review orchestrator agent calls."""
from __future__ import annotations

from typing import Mapping

from .config import load_config
from .layout import fixer_split
from .pool import (
    BUSY_GRACE_SEC,
    DRIFT_GONE,
    DRIFT_NOTHING_NEW_OR_GONE,
    SCREEN_BUSY_LIMIT_SEC,
    AgentPool,
    RunnerError,
    check_review_file,
    response_id,
    retry_text,
    same_commits,
    template_filler_lines,
)
from .session import format_tab_label
from .status import StatusError

__all__ = [
    "BUSY_GRACE_SEC",
    "DRIFT_GONE",
    "DRIFT_NOTHING_NEW_OR_GONE",
    "SCREEN_BUSY_LIMIT_SEC",
    "Runner",
    "RunnerError",
    "check_review_file",
    "retry_text",
    "template_filler_lines",
]


class Runner(AgentPool):
    """Code-review workflow runner over the shared AgentPool engine."""

    def _call_load_config(self, environ: Mapping[str, str]):
        return load_config(environ=environ)

    def start_reviewers(self) -> dict:
        return self.start_reviewers_pool(record_tree_hash=True, abort_on_place_error=False)

    def collect(self) -> dict:
        return self.collect_reviewers(template_name="reviewer.md", check_drift=True)

    def start_fixer(self) -> dict:
        fx = self.run["fixer"]
        name = fx["name"]
        if name in self.status.data["agents"]:
            raise RunnerError(f"fixer {name} is already started")
        env = self._agent_env(name, fx["profile"], fx["kind"])
        base_label = format_tab_label(
            self.run_kind,
            self.run.get("tab_title"),
            run_id=self.run_id,
            tab_prefix=self.spec.tab_prefix,
            role="fixer",
            profile=fx["profile"],
            multi_model=True,
        )
        terminal_id: str | None = None
        self.log(f"start-fixer {name} layout={self.layout}")
        if self.layout == "tabs":
            r = self.herdr.tab_create(self.run["workspace_id"], self.repo, base_label, env)
            if not r.ok or not r.result:
                raise RunnerError(f"herdr tab create failed: {r.error_code}: {r.message}")
            try:
                tab, pane = r.result["tab"]["tab_id"], r.result["root_pane"]["pane_id"]
            except (KeyError, TypeError) as e:
                ident = response_id(r.result, "tab", "tab_id")
                if ident:
                    self.herdr.tab_close(ident)
                raise RunnerError(f"unexpected `tab create` response: {(r.text or '')[:300]}") from e
            raw_tid = r.result["root_pane"].get("terminal_id") if isinstance(r.result["root_pane"], Mapping) else None
            terminal_id = raw_tid if isinstance(raw_tid, str) and raw_tid else None
        else:
            tab, orch_pane = self._orch_pane()
            step = fixer_split()
            r = self.herdr.pane_split(orch_pane, step.direction, step.ratio, self.repo, env)
            if not r.ok or not r.result:
                raise RunnerError(f"herdr pane split failed: {r.error_code}: {r.message}")
            try:
                pane = r.result["pane"]["pane_id"]
            except (KeyError, TypeError) as e:
                ident = response_id(r.result, "pane", "pane_id")
                if ident:
                    self.herdr.pane_close(ident)
                raise RunnerError(f"unexpected `pane split` response: {(r.text or '')[:300]}") from e
            raw_tid = r.result["pane"].get("terminal_id") if isinstance(r.result["pane"], Mapping) else None
            terminal_id = raw_tid if isinstance(raw_tid, str) and raw_tid else None
        self.status.add_agent(
            name, role="fixer", profile=fx["profile"], kind=fx["kind"], state="starting",
            tab=tab, pane=pane, tab_label=base_label, terminal_id=terminal_id, result_file=None,
        )
        self._relabel(name, "starting")
        self._start_agent(name, fx, pane)
        try:
            self.status.set_phase("fixing", allowed_phases=self.spec.phases)
        except StatusError as e:
            raise RunnerError(str(e)) from e
        return {"name": name, **self._summary(name)}

    def finish(self, commits: list[str]) -> dict:
        data = self.status.data
        passed = [c.strip() for c in commits if c and c.strip()]
        # `--commits` is the orchestrator's recollection; git knows what actually landed, until the branch is
        # switched or rewritten.
        computed = self._log_commits()
        recorded = passed if computed is None else computed
        if computed is not None and passed and not same_commits(passed, computed):
            self.log(f"finish: --commits {passed} does not match {computed} from git; recording git's list")
        self.status.set("commits", recorded)
        self.status.set("waiting_for_user", False)
        try:
            self.status.set_phase("finished", allowed_phases=self.spec.phases)
        except StatusError as e:
            raise RunnerError(str(e)) from e
        self._relabel_orch(" ✓")
        reviews = sum(1 for a in self.status.agents_by_role("reviewer").values() if a["state"] == "collected")
        self.herdr.notification_show(
            "herdr-review: готово",
            body=f"{self._notification_tag()}: отзывов {reviews}, коммитов {len(data['commits'])}",
            sound="done",
        )
        stopped = self._stop_queue_holder()          # before scratch/ goes: the command may run there
        closed: list[str] = []
        if self.run.get("close_agents_on_finish") and self.spec.auto_close_allowed:
            closed, _, _, _ = self._close_all(self._agent_targets(), "finish")
        self._remove_scratch()
        self.status.save()
        result = {"phase": "finished", "commits": data["commits"], "closed": closed}
        if stopped:
            result["exclusive_stopped"] = stopped
        return result
