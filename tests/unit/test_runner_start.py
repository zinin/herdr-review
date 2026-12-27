import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from herdr_review import PROMPTS_DIR, agy
from herdr_review.config import parse_config
from herdr_review.dialogs import ADD_DIR_REFUSAL, AGY_LOGIN_REFUSAL, AGY_TRUST_REFUSAL, MCP_REFUSAL, MCP_UNCHECKED
from herdr_review.herdr import HerdrResult
from herdr_review.runner import Runner, RunnerError, check_review_file
from herdr_review.status import RunStatus
from tests.unit.fakeherdr import FakeHerdr
from tests.unit.test_agy import FakeClock
from tests.unit.test_dialogs import AGY_LOGIN_METHOD, AGY_LOGIN_OAUTH, AGY_TRUST_SCREEN, CLAUDE_ADD_DIR, CLAUDE_IDLE, MCP_MANY, MCP_MANY_NARROW, MCP_ONE

MIMO_CONFIG = '{"model": "xiaomi-token-plan-sgp/mimo-v2.6-pro"}'
RAW = {
    "profiles": {
        "claude-opus": {"kind": "claude", "args": ["--model", "opus"], "env": {"TOKEN": "s3cret"}},
        "codex": {"kind": "codex", "args": ["-m", "gpt-5.5"]},
        "gemini": {"kind": "gemini", "args": ["--yolo"]},
        "grok": {"kind": "grok", "args": ["-m", "grok-4.6"]},
        "mimo": {"kind": "opencode", "env": {"OPENCODE_CONFIG_CONTENT": MIMO_CONFIG}},
        "agy": {"kind": "agy", "args": ["--mode", "auto"]},
    },
    "presets": {"default": {"reviewers": ["claude-opus", "codex", "gemini"], "orchestrator": "claude-opus", "fixer": "codex"}},
}


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def make_repo(d: Path) -> Path:
    repo = d / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "master")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "T")
    (repo / "a.txt").write_text("one\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "init")
    return repo


def make_run(root: Path, repo: Path, layout="tabs", reviewers=("claude-opus", "codex", "gemini"), close=False, fixer="codex") -> Path:
    """Write run.json + status.json the way launch does (Task 10), without herdr."""
    run_dir = root / "runs" / "repo" / "20260908-100000-hrtest"
    (run_dir / "prompts").mkdir(parents=True)
    (run_dir / "reviews").mkdir()
    cfg = parse_config(RAW, {})
    def spec(p, name):
        pr = cfg.profiles[p]
        return {"name": name, "profile": p, "kind": pr.kind, "args": pr.args, "env_keys": sorted(pr.env)}
    run = {
        "run_id": "hrtest", "run_dir": str(run_dir), "repo": str(repo), "project": "repo", "branch": "feat", "base": "master",
        "merge_base": "0" * 40, "description": "d", "plan": "p", "autodecide": False, "layout": layout, "checkin_sec": 300,
        "close_agents_on_finish": close, "workspace_id": "w1",
        "reviewers": [spec(p, f"hrtest-{p}") for p in reviewers],
        "orchestrator": spec("claude-opus", "hrtest-orch"), "fixer": spec(fixer, "hrtest-fixer"),
        "runner": "/opt/hr/bin/herdr-review", "started_at": "2026-09-08T10:00:00+0000",
    }
    (run_dir / "run.json").write_text(json.dumps(run))
    for p in reviewers:
        (run_dir / "prompts" / f"{p}.md").write_text(f"review prompt for {p}\n")
    st = RunStatus.create(run_dir, run_id="hrtest", repo=str(repo), layout=layout)
    st.set("orchestrator", {"name": "hrtest-orch", "profile": "claude-opus", "kind": "claude", "tab": "w1:t1", "pane": "w1:p1"})
    st.set_phase("reviewing")
    return run_dir


def write_agy_state(run_dir: Path, agent: str, **fields) -> None:
    """The state file as the sensor writes it: idle and nothing pending unless <fields> say otherwise."""
    path = agy.state_path(run_dir, agent)
    path.parent.mkdir(exist_ok=True)
    state = {"agent_state": "idle", "confirm": False, "tasks": 0, "pending_input": 0, "subagents": 0, **fields}
    path.write_text(json.dumps(state))


class RunnerBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = make_repo(self.root)
        self.herdr = FakeHerdr()
        self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"      # the orchestrator's tab, as launch opened it for make_run
        self.clock = FakeClock()
        self.cfg = parse_config(RAW, {})
        patcher = mock.patch("herdr_review.runner.load_config", return_value=self.cfg)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def runner(self, run_dir: Path) -> Runner:
        return Runner(run_dir, herdr=self.herdr, poll_sec=0, clock=self.clock, sleep=self.clock.sleep)


class StartReviewersTest(RunnerBase):
    def test_tabs_layout_starts_every_reviewer(self):
        run_dir = make_run(self.root, self.repo)
        out = self.runner(run_dir).start_reviewers()
        self.assertEqual({n: a["state"] for n, a in out["agents"].items()}, {"hrtest-claude-opus": "working", "hrtest-codex": "working", "hrtest-gemini": "working"})
        tabs = self.herdr.calls_named("tab_create")
        self.assertEqual([t[3] for t in tabs], ["rv-hrtest: claude-opus", "rv-hrtest: codex", "rv-hrtest: gemini"])
        self.assertEqual(tabs[0][4], {"HERDR_REVIEW_RUN": str(run_dir), "GIT_OPTIONAL_LOCKS": "0", "TOKEN": "s3cret",
                                      "HERDR_REVIEW_AGENT": "hrtest-claude-opus"})
        self.assertEqual(tabs[1][4], {"HERDR_REVIEW_RUN": str(run_dir), "GIT_OPTIONAL_LOCKS": "0",
                                      "HERDR_REVIEW_AGENT": "hrtest-codex"})
        starts = self.herdr.calls_named("agent_start")
        self.assertEqual(starts[1], ("agent_start", "hrtest-codex", "codex", "w1:p3", ["-m", "gpt-5.5"]))
        prompts = self.herdr.calls_named("agent_prompt")
        self.assertEqual(prompts[1][2], f"Read {run_dir}/prompts/codex.md and follow it exactly.")
        self.assertEqual(prompts[1][3:], ("working", 30000))
        self.assertIn(("tab_rename", "w1:t3", "rv-hrtest: codex ⏳"), self.herdr.calls)
        status = json.loads((run_dir / "status.json").read_text())
        self.assertEqual(status["phase"], "reviewing")
        self.assertEqual(len(status["tree_hash_before"]), 64)
        a = status["agents"]["hrtest-codex"]
        self.assertEqual((a["role"], a["profile"], a["tab"], a["pane"], a["prompted"], a["retries"]), ("reviewer", "codex", "w1:t3", "w1:p3", True, 0))
        self.assertEqual(a["result_file"], str(run_dir / "reviews" / "codex.md"))
        self.assertNotIn("s3cret", (run_dir / "runner.log").read_text())

    def test_an_agy_reviewer_waiting_for_a_confirmation_gets_no_review_prompt(self):
        # herdr does not see agy's file dialog and would type the review prompt into it
        run_dir = make_run(self.root, self.repo, reviewers=("agy",))
        write_agy_state(run_dir, "hrtest-agy", confirm=True, context_window=1000000)
        out = self.runner(run_dir).start_reviewers()
        self.assertEqual([c for c in self.herdr.calls_named("agent_prompt") if c[1] == "hrtest-agy"], [])
        a = out["agents"]["hrtest-agy"]
        self.assertEqual((a["state"], a["reason"]), ("blocked", "agy waits for a confirmation"))

    def test_an_untracked_file_nobody_can_read_does_not_stop_the_start(self):
        locked = self.repo / "secret.txt"                   # like a root-owned 0600 file from a Docker bind mount
        locked.write_text("s3cret\n")
        locked.chmod(0)
        try:
            run_dir = make_run(self.root, self.repo, reviewers=("codex",))
            out = self.runner(run_dir).start_reviewers()
            self.assertEqual(out["agents"]["hrtest-codex"]["state"], "working")
            self.assertEqual(len(json.loads((run_dir / "status.json").read_text())["tree_hash_before"]), 64)
        finally:
            locked.chmod(0o644)

    def test_grid_layout_splits_orchestrator_pane(self):
        run_dir = make_run(self.root, self.repo, layout="grid")
        out = self.runner(run_dir).start_reviewers()
        splits = self.herdr.calls_named("pane_split")
        self.assertEqual([(s[1], s[2], s[3]) for s in splits], [("w1:p1", "right", 0.35), ("w1:p2", "down", 0.5), ("w1:p2", "right", 0.5)])
        self.assertEqual(splits[0][5]["TOKEN"], "s3cret")          # row1 belongs to claude-opus
        self.assertNotIn("TOKEN", splits[1][5])                    # row2 belongs to gemini
        self.assertEqual(self.herdr.calls_named("tab_create"), [])
        status = json.loads((run_dir / "status.json").read_text())
        self.assertEqual(status["agents"]["hrtest-claude-opus"]["pane"], "w1:p2")
        self.assertEqual(status["agents"]["hrtest-codex"]["pane"], "w1:p4")
        self.assertEqual(status["agents"]["hrtest-gemini"]["pane"], "w1:p3")
        self.assertIn(("pane_rename", "w1:p4", "rv-hrtest: codex ⏳"), self.herdr.calls)
        self.assertEqual(out["agents"]["hrtest-gemini"]["tab"], "w1:t1")

    def test_start_failures_are_recorded_not_raised(self):
        run_dir = make_run(self.root, self.repo)
        self.herdr.start_errors["hrtest-codex"] = ("agent_start_failed", "codex: command not found")
        self.herdr.start_errors["hrtest-gemini"] = ("agent_not_ready", "blocked during startup")
        self.herdr.pane_screens["w1:p3"] = "bash: codex: command not found\n"
        out = self.runner(run_dir).start_reviewers()
        self.assertEqual(out["agents"]["hrtest-codex"]["state"], "failed")
        self.assertIn("command not found", out["agents"]["hrtest-codex"]["reason"])
        self.assertEqual(out["agents"]["hrtest-gemini"]["state"], "blocked-start")
        status = json.loads((run_dir / "status.json").read_text())
        self.assertIn("command not found", status["agents"]["hrtest-codex"]["last_screen"])
        self.assertFalse(status["agents"]["hrtest-gemini"]["prompted"])
        self.assertIn(("tab_rename", "w1:t3", "rv-hrtest: codex ✗"), self.herdr.calls)
        self.assertIn(("tab_rename", "w1:t4", "rv-hrtest: gemini ❓"), self.herdr.calls)
        self.assertEqual([c for c in self.herdr.calls_named("agent_prompt") if c[1] == "hrtest-gemini"], [])

    def test_trust_dialog_resolved_then_prompted(self):
        run_dir = make_run(self.root, self.repo, reviewers=("claude-opus",))
        self.herdr.start_errors["hrtest-claude-opus"] = ("agent_not_ready", "blocked during startup")
        self.herdr.screens["hrtest-claude-opus"] = "❯ No, exit\n  Yes, I trust this folder\n"
        out = self.runner(run_dir).start_reviewers()
        self.assertEqual(out["agents"]["hrtest-claude-opus"]["state"], "working")
        self.assertIn(("agent_send_keys", "hrtest-claude-opus", ("down", "enter")), self.herdr.calls)

    def test_an_agy_reviewer_or_fixer_on_a_login_screen_fails_without_keys_or_prompt(self):
        for idx, screen in enumerate((AGY_LOGIN_METHOD, AGY_LOGIN_OAUTH)):
            with self.subTest(screen=idx):
                run_dir = make_run(self.root / f"agy-{idx}", self.repo, reviewers=("agy",), fixer="agy")
                write_agy_state(run_dir, "hrtest-agy", context_window=0)
                write_agy_state(run_dir, "hrtest-fixer", context_window=0)
                herdr = FakeHerdr()
                herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
                herdr.screens["hrtest-agy"] = screen
                herdr.pane_screens["w1:p2"] = screen
                herdr.screens["hrtest-fixer"] = screen
                herdr.pane_screens["w1:p3"] = screen
                clock = FakeClock()
                r = Runner(run_dir, herdr=herdr, poll_sec=0, clock=clock, sleep=clock.sleep)
                rv = r.start_reviewers()["agents"]["hrtest-agy"]
                self.assertEqual((rv["state"], rv["reason"]), ("failed", AGY_LOGIN_REFUSAL))
                fx = r.start_fixer()
                self.assertEqual((fx["state"], fx["reason"]), ("failed", AGY_LOGIN_REFUSAL))
                self.assertEqual(herdr.calls_named("agent_send_keys"), [])
                self.assertEqual(herdr.calls_named("agent_prompt"), [])

    def test_agy_reviewer_and_fixer_wait_for_sensor_before_mcp_check_and_prompt(self):
        run_dir = make_run(self.root / "agy-wait", self.repo, reviewers=("agy",), fixer="agy")
        herdr = FakeHerdr()
        herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
        shell = "user@host:~$ agy --mode auto\n"
        herdr.screens["hrtest-agy"] = shell
        herdr.pane_screens["w1:p2"] = shell
        herdr.screens["hrtest-fixer"] = shell
        herdr.pane_screens["w1:p3"] = shell

        def on_sleep(t: float) -> None:
            if t == 1.0:
                write_agy_state(run_dir, "hrtest-agy", agent_state="initializing", context_window=0, seq=1)
            elif t == 2.0:
                write_agy_state(run_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=2)
                herdr.screens["hrtest-agy"] = AGY_LOGIN_METHOD
                herdr.pane_screens["w1:p2"] = AGY_LOGIN_METHOD
            elif t == 3.0:
                write_agy_state(run_dir, "hrtest-fixer", agent_state="authenticating", context_window=0, seq=1)
            elif t == 4.0:
                write_agy_state(run_dir, "hrtest-fixer", agent_state="idle", context_window=1000000, seq=2)
                herdr.screens["hrtest-fixer"] = AGY_LOGIN_OAUTH
                herdr.pane_screens["w1:p3"] = AGY_LOGIN_OAUTH

        clock = FakeClock(on_sleep=on_sleep)
        r = Runner(run_dir, herdr=herdr, poll_sec=0, clock=clock, sleep=clock.sleep)
        rv = r.start_reviewers()["agents"]["hrtest-agy"]
        self.assertEqual((rv["state"], rv["reason"]), ("failed", AGY_LOGIN_REFUSAL))
        self.assertEqual(clock.t, 2.0)

        fx = r.start_fixer()
        self.assertEqual((fx["state"], fx["reason"]), ("failed", AGY_LOGIN_REFUSAL))
        self.assertEqual(clock.t, 4.0)
        self.assertEqual(herdr.calls_named("agent_send_keys"), [])
        self.assertEqual(herdr.calls_named("agent_prompt"), [])

    def test_agy_reviewer_fails_early_when_exiting_during_readiness_wait(self):
        run_dir = make_run(self.root, self.repo, reviewers=("agy",))
        self.herdr.agent_status["hrtest-agy"] = ["gone"]
        self.herdr.pane_screens["w1:p2"] = "Fatal: TOKEN=s3cret crash\n"
        out = self.runner(run_dir).start_reviewers()
        a = out["agents"]["hrtest-agy"]
        self.assertEqual((a["state"], a["reason"]), ("failed", "agent exited before its interface was ready"))
        self.assertEqual(self.clock.t, 2.0)
        disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["agents"]["hrtest-agy"]
        self.assertIn("TOKEN=***", disk["last_screen"])
        self.assertNotIn("s3cret", disk["last_screen"])
        self.assertEqual(self.herdr.calls_named("agent_prompt"), [])

    def test_agy_reviewer_preserves_concurrent_run_fail_during_readiness_wait(self):
        run_dir = make_run(self.root, self.repo, reviewers=("agy",))

        def on_sleep(t: float) -> None:
            if t == 1.0:
                other_clock = FakeClock()
                other = Runner(run_dir, herdr=self.herdr, poll_sec=0, clock=other_clock, sleep=other_clock.sleep)
                other.fail("hrtest-agy", "stopped by orchestrator")
            elif t == 1.5:
                write_agy_state(run_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)

        clock = FakeClock(on_sleep=on_sleep)
        r = Runner(run_dir, herdr=self.herdr, poll_sec=0, clock=clock, sleep=clock.sleep)
        out = r.start_reviewers()
        a = out["agents"]["hrtest-agy"]
        self.assertEqual((a["state"], a["reason"]), ("failed", "stopped by orchestrator"))
        disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["agents"]["hrtest-agy"]
        self.assertEqual((disk["state"], disk["reason"]), ("failed", "stopped by orchestrator"))
        self.assertEqual(self.herdr.calls_named("agent_prompt"), [])

    def test_agy_reviewer_preserves_concurrent_run_fail_during_confirm_prompt(self):
        for case, turns_working in (("sensor_turns_working", True), ("sensor_stays_idle", False)):
            with self.subTest(case=case):
                run_dir = make_run(self.root / f"agy-fail-confirm-{case}", self.repo, reviewers=("agy",))
                herdr = FakeHerdr()
                herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
                herdr.screens["hrtest-agy"] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
                write_agy_state(run_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)

                def on_sleep(t: float) -> None:
                    if t == 1.0:
                        other_clock = FakeClock()
                        other = Runner(run_dir, herdr=herdr, poll_sec=0, clock=other_clock, sleep=other_clock.sleep)
                        other.fail("hrtest-agy", "stopped by orchestrator")
                    elif turns_working and t == 2.0:
                        write_agy_state(run_dir, "hrtest-agy", agent_state="working", context_window=1000000, seq=2)

                clock = FakeClock(on_sleep=on_sleep)
                r = Runner(run_dir, herdr=herdr, poll_sec=0, clock=clock, sleep=clock.sleep)
                out = r.start_reviewers()
                a = out["agents"]["hrtest-agy"]
                self.assertEqual((a["state"], a["reason"]), ("failed", "stopped by orchestrator"))
                disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["agents"]["hrtest-agy"]
                self.assertEqual((disk["state"], disk["reason"]), ("failed", "stopped by orchestrator"))
                self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)

    def test_agy_start_logs_unsettled_state_after_settle_cap(self):
        run_dir = make_run(self.root / "agy-unsettled-log", self.repo, reviewers=("agy",))
        herdr = FakeHerdr()
        herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
        herdr.screens["hrtest-agy"] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        write_agy_state(run_dir, "hrtest-agy", agent_state="idle", context_window=0, seq=1)
        orig_prompt = herdr.agent_prompt

        def prompt_working(agent, text, until=None, timeout_ms=None):
            write_agy_state(run_dir, "hrtest-agy", agent_state="working", context_window=1000000, seq=2)
            return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

        herdr.agent_prompt = prompt_working
        clock = FakeClock()
        r = Runner(run_dir, herdr=herdr, poll_sec=0, clock=clock, sleep=clock.sleep)
        out = r.start_reviewers()
        self.assertEqual(out["agents"]["hrtest-agy"]["state"], "working")
        self.assertEqual(clock.t, 10.0)
        log_text = (run_dir / "runner.log").read_text(encoding="utf-8")
        self.assertIn(
            "hrtest-agy: agy state did not settle within 10s (agent_state='idle', context_window=0); proceeding",
            log_text,
        )

    def test_agy_sequential_reviewers_cap_timeout_to_10s_after_first_missing_sensor(self):
        raw = {
            **RAW,
            "profiles": {
                **RAW["profiles"],
                "agy-a": {"kind": "agy", "args": ["--mode", "auto"]},
                "agy-b": {"kind": "agy", "args": ["--mode", "auto"]},
            },
        }
        cfg = parse_config(raw, {})
        run_dir = self.root / "runs" / "repo" / "20260908-100000-hrseq"
        (run_dir / "prompts").mkdir(parents=True)
        (run_dir / "reviews").mkdir()
        def spec(p, name):
            pr = cfg.profiles[p]
            return {"name": name, "profile": p, "kind": pr.kind, "args": pr.args, "env_keys": sorted(pr.env)}
        run = {
            "run_id": "hrseq", "run_dir": str(run_dir), "repo": str(self.repo), "project": "repo",
            "branch": "feat", "base": "master", "merge_base": "0" * 40, "description": "d", "plan": "p",
            "autodecide": False, "layout": "tabs", "checkin_sec": 300, "close_agents_on_finish": False,
            "workspace_id": "w1",
            "reviewers": [spec("agy-a", "hrseq-agy-a"), spec("agy-b", "hrseq-agy-b")],
            "orchestrator": spec("claude-opus", "hrseq-orch"), "fixer": spec("codex", "hrseq-fixer"),
            "runner": "/opt/hr/bin/herdr-review", "started_at": "2026-09-08T10:00:00+0000",
        }
        (run_dir / "run.json").write_text(json.dumps(run), encoding="utf-8")
        for p in ("agy-a", "agy-b"):
            (run_dir / "prompts" / f"{p}.md").write_text(f"review prompt for {p}\n", encoding="utf-8")
        st = RunStatus.create(run_dir, run_id="hrseq", repo=str(self.repo), layout="tabs")
        st.set("orchestrator", {"name": "hrseq-orch", "profile": "claude-opus", "kind": "claude", "tab": "w1:t1", "pane": "w1:p1"})
        st.set_phase("reviewing")

        self.herdr.tab_labels["w1:t1"] = "rv-hrseq: orch"
        with mock.patch("herdr_review.runner.load_config", return_value=cfg):
            r = self.runner(run_dir)
            out = r.start_reviewers()
        self.assertEqual(self.clock.t, 40.0)
        self.assertEqual(out["agents"]["hrseq-agy-a"]["state"], "working")
        self.assertEqual(out["agents"]["hrseq-agy-b"]["state"], "working")
        disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["agents"]
        self.assertTrue(disk["hrseq-agy-a"]["agy_state_missing"])
        self.assertTrue(disk["hrseq-agy-b"]["agy_state_missing"])
        log_text = (run_dir / "runner.log").read_text(encoding="utf-8")
        self.assertEqual(log_text.count("hrseq-agy-a: no agy state file within 30s; going by herdr's status alone"), 1)
        self.assertEqual(log_text.count("hrseq-agy-b: no agy state file within 10s; going by herdr's status alone"), 1)
        # Observing later must not log the missing-sensor warning a second time.
        self.herdr.agent_status["hrseq-agy-a"] = ["done"]
        self.herdr.agent_status["hrseq-agy-b"] = ["done"]
        r.wait()
        log_after = (run_dir / "runner.log").read_text(encoding="utf-8")
        self.assertEqual(log_after.count("no agy state file"), 2)

    def test_agy_false_working_retries_once_in_place_and_preserves_collect_retries(self):
        run_dir = make_run(self.root, self.repo, reviewers=("agy",))
        write_agy_state(run_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
        self.herdr.screens["hrtest-agy"] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        orig_prompt = self.herdr.agent_prompt
        attempts = {"n": 0}

        def prompt_hook(agent, text, until=None, timeout_ms=None):
            attempts["n"] += 1
            if attempts["n"] == 2:
                write_agy_state(run_dir, "hrtest-agy", agent_state="working", context_window=1000000, seq=2)
            return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

        self.herdr.agent_prompt = prompt_hook
        out = self.runner(run_dir).start_reviewers()
        self.assertEqual(out["agents"]["hrtest-agy"]["state"], "working")
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 2)
        self.assertEqual(self.clock.t, 15.0)
        disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["agents"]["hrtest-agy"]
        self.assertEqual((disk["collect_retries"], disk["retries"], disk["prompted"]), (0, 0, True))

    def test_agy_false_working_twice_lands_in_prompt_stalled_with_prompted_true(self):
        run_dir = make_run(self.root, self.repo, reviewers=("agy",))
        write_agy_state(run_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
        self.herdr.screens["hrtest-agy"] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        out = self.runner(run_dir).start_reviewers()
        a = out["agents"]["hrtest-agy"]
        self.assertEqual((a["state"], a["reason"]), ("prompt_stalled", "herdr reported working, but agy sensor stayed idle"))
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 2)
        self.assertEqual(self.clock.t, 30.0)
        disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["agents"]["hrtest-agy"]
        self.assertTrue(disk["prompted"])

    def test_agy_stall_upgraded_to_working_when_sensor_turns_working_at_6s(self):
        run_dir = make_run(self.root, self.repo, reviewers=("agy",))
        write_agy_state(run_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
        self.herdr.screens["hrtest-agy"] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        self.herdr.prompt_errors["hrtest-agy"] = ("agent_prompt_stalled", "no activity")
        clock = FakeClock(
            on_sleep=lambda t: write_agy_state(
                run_dir, "hrtest-agy", agent_state="working", context_window=1000000, seq=2
            ) if t == 6.0 else None
        )
        r = Runner(run_dir, herdr=self.herdr, poll_sec=0, clock=clock, sleep=clock.sleep)
        out = r.start_reviewers()
        self.assertEqual(out["agents"]["hrtest-agy"]["state"], "working")
        self.assertTrue(r.status.agent("hrtest-agy")["prompted"])
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)
        self.assertEqual(clock.t, 6.0)

    def test_agy_prompt_confirm_sets_blocked_with_prompted_true(self):
        run_dir = make_run(self.root, self.repo, reviewers=("agy",))
        write_agy_state(run_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
        orig_prompt = self.herdr.agent_prompt

        def prompt_confirm(agent, text, until=None, timeout_ms=None):
            write_agy_state(run_dir, "hrtest-agy", agent_state="tool_use", confirm=True, context_window=1000000, seq=2)
            return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

        self.herdr.agent_prompt = prompt_confirm
        out = self.runner(run_dir).start_reviewers()
        a = out["agents"]["hrtest-agy"]
        self.assertEqual((a["state"], a["reason"]), ("blocked", "agy waits for a confirmation"))
        disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["agents"]["hrtest-agy"]
        self.assertTrue(disk["prompted"])
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)

    def test_agy_prompt_fresh_error_sets_failed_with_prompted_true_and_clean_reason(self):
        run_dir = make_run(self.root, self.repo, reviewers=("agy",))
        write_agy_state(run_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
        self.herdr.pane_screens["w1:p2"] = "Error: quota exceeded\n"
        orig_prompt = self.herdr.agent_prompt

        def prompt_error(agent, text, until=None, timeout_ms=None):
            write_agy_state(run_dir, "hrtest-agy", agent_state="error", context_window=1000000, seq=2)
            return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

        self.herdr.agent_prompt = prompt_error
        out = self.runner(run_dir).start_reviewers()
        a = out["agents"]["hrtest-agy"]
        self.assertEqual((a["state"], a["reason"]), ("failed", "agy entered error state after prompt"))
        self.assertNotIn("agy_error:", a["reason"])
        disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["agents"]["hrtest-agy"]
        self.assertTrue(disk["prompted"])
        self.assertEqual(disk["last_screen"], "Error: quota exceeded\n")
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)

    def test_agy_stalled_prompt_refuses_login_or_trust_dialog_without_retry(self):
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        for label, dialog_screen, expected_refusal in (
            ("login_oauth", AGY_LOGIN_OAUTH, AGY_LOGIN_REFUSAL),
            ("trust", AGY_TRUST_SCREEN, AGY_TRUST_REFUSAL),
        ):
            with self.subTest(dialog=label):
                run_dir = make_run(self.root / f"agy-stall-{label}", self.repo, reviewers=("agy",))
                herdr = FakeHerdr()
                herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
                write_agy_state(run_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
                # 1st read: _start_agent mcp_check; 2nd read: before_screen; 3rd read: pre-retry mcp_check
                herdr.reads["hrtest-agy"] = [tui, tui, dialog_screen]
                herdr.pane_screens["w1:p2"] = dialog_screen
                herdr.prompt_errors["hrtest-agy"] = ("agent_prompt_stalled", "no activity")
                clock = FakeClock()
                r = Runner(run_dir, herdr=herdr, poll_sec=0, clock=clock, sleep=clock.sleep)

                out = r.start_reviewers()
                a = out["agents"]["hrtest-agy"]
                self.assertEqual((a["state"], a["reason"]), ("failed", expected_refusal))
                self.assertNotIn("agy_refusal:", a["reason"])
                disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["agents"]["hrtest-agy"]
                self.assertTrue(disk["prompted"])
                self.assertEqual(disk["last_screen"], dialog_screen)
                self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)
                self.assertEqual(herdr.calls_named("agent_send_keys"), [])
                log_text = (run_dir / "runner.log").read_text(encoding="utf-8")
                self.assertIn(f"hrtest-agy: startup dialog refused after stalled prompt: {expected_refusal}", log_text)

                collected = r.collect()
                self.assertEqual(collected["failed"], {"hrtest-agy": expected_refusal})
                self.assertEqual(collected["pending"], [])
                self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)

    def test_agy_stalled_prompt_sensor_working_beats_refusal_text_on_screen(self):
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        run_dir = make_run(self.root / "agy-stall-working-beats-refusal", self.repo, reviewers=("agy",))
        herdr = FakeHerdr()
        herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
        write_agy_state(run_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
        herdr.screens["hrtest-agy"] = tui
        herdr.prompt_errors["hrtest-agy"] = ("agent_prompt_stalled", "no activity")
        orig_read = herdr.agent_read
        reads = {"n": 0}

        def read_hook(agent, source="visible", lines=60):
            reads["n"] += 1
            # 1st read: _start_agent mcp_check; 2nd read: before_screen; 3rd read: pre-retry mcp_check
            if reads["n"] == 3:
                write_agy_state(run_dir, "hrtest-agy", agent_state="working", context_window=1000000, seq=2)
                herdr.screens["hrtest-agy"] = AGY_LOGIN_OAUTH
            return orig_read(agent, source=source, lines=lines)

        herdr.agent_read = read_hook
        clock = FakeClock()
        r = Runner(run_dir, herdr=herdr, poll_sec=0, clock=clock, sleep=clock.sleep)
        out = r.start_reviewers()
        self.assertEqual(out["agents"]["hrtest-agy"]["state"], "working")
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)

    def test_agy_recovery_prompt_clears_stale_reason_and_last_screen(self):
        for case, initial_state, reason, screen in (
            ("from_prompt_stalled", "prompt_stalled", "herdr reported working, but agy sensor stayed idle", None),
            ("from_failed", "failed", "agy entered error state after prompt", "Error: old crash\n"),
        ):
            with self.subTest(case=case):
                run_dir = make_run(self.root / case, self.repo, reviewers=("agy",))
                herdr = FakeHerdr()
                herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
                write_agy_state(run_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
                orig_prompt = herdr.agent_prompt
                seq = {"n": 1}

                def prompt_working(agent, text, until=None, timeout_ms=None):
                    seq["n"] += 1
                    write_agy_state(run_dir, "hrtest-agy", agent_state="working", context_window=1000000, seq=seq["n"])
                    return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

                herdr.agent_prompt = prompt_working
                clock = FakeClock()
                r = Runner(run_dir, herdr=herdr, poll_sec=0, clock=clock, sleep=clock.sleep)
                r.start_reviewers()
                r.status.set_agent_state("hrtest-agy", initial_state, reason=reason, last_screen=screen)
                write_agy_state(run_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=seq["n"])
                out = r.prompt("hrtest-agy")
                self.assertEqual((out["state"], out["reason"]), ("working", None))
                disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["agents"]["hrtest-agy"]
                self.assertIsNone(disk["reason"])
                self.assertIsNone(disk["last_screen"])

    def test_pool_start_scopes_dialogs_by_agent_kind(self):
        run_dir = make_run(self.root / "scope-pool", self.repo, reviewers=("codex",))
        herdr = FakeHerdr()
        herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
        herdr.screens["hrtest-codex"] = AGY_LOGIN_METHOD
        r = Runner(run_dir, herdr=herdr, poll_sec=0, sleep=lambda s: None)
        out = r.start_reviewers()["agents"]["hrtest-codex"]
        self.assertEqual(out["state"], "working")

    def test_prompt_stalled_and_blocked_prompt_results(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex", "gemini"))
        self.herdr.prompt_errors["hrtest-codex"] = ("agent_prompt_stalled", "no activity")
        self.herdr.prompt_errors["hrtest-gemini"] = ("agent_blocked", "dialog open")
        out = self.runner(run_dir).start_reviewers()
        self.assertEqual(out["agents"]["hrtest-codex"]["state"], "prompt_stalled")
        self.assertEqual(out["agents"]["hrtest-gemini"]["state"], "blocked")
        status = json.loads((run_dir / "status.json").read_text())
        self.assertTrue(status["agents"]["hrtest-codex"]["prompted"])

    def test_tab_create_failure_is_runner_error(self):
        run_dir = make_run(self.root, self.repo)
        self.herdr.tab_create = lambda *a, **k: HerdrResult(False, 1, error_code="server_error", message="boom")
        with self.assertRaises(RunnerError):
            self.runner(run_dir).start_reviewers()

    def test_partial_tab_create_rolls_back_and_allows_retry(self):
        run_dir = make_run(self.root, self.repo, reviewers=("claude-opus", "codex"))
        orig = self.herdr.tab_create
        n = {"i": 0}

        def flaky(workspace, cwd, label, env, focus=False):
            n["i"] += 1
            if n["i"] == 2:
                return HerdrResult(False, 1, error_code="server_error", message="boom")
            return orig(workspace, cwd, label, env, focus)

        self.herdr.tab_create = flaky
        r = self.runner(run_dir)
        with self.assertRaises(RunnerError):
            r.start_reviewers()
        self.assertEqual(self.herdr.calls_named("tab_close"), [("tab_close", "w1:t2")])
        self.assertEqual(r.status.agents_by_role("reviewer"), {})
        self.herdr.tab_create = orig
        out = r.start_reviewers()
        self.assertEqual(sorted(out["agents"]), ["hrtest-claude-opus", "hrtest-codex"])

    def test_start_reviewers_twice_is_runner_error(self):
        run_dir = make_run(self.root, self.repo)
        r = self.runner(run_dir)
        r.start_reviewers()
        with self.assertRaises(RunnerError) as ctx:
            r.start_reviewers()
        self.assertIn("already started", str(ctx.exception))

    def test_tab_create_without_ids_is_runner_error(self):
        run_dir = make_run(self.root, self.repo)
        self.herdr.tab_create = lambda *a, **k: HerdrResult(True, 0, result={"type": "tab_created"})
        with self.assertRaises(RunnerError) as ctx:
            self.runner(run_dir).start_reviewers()
        self.assertIn("unexpected", str(ctx.exception).lower())

    def test_missing_status_is_runner_error(self):
        with self.assertRaises(RunnerError):
            Runner(self.root / "nope", herdr=self.herdr)

    def test_unavailable_config_fails_when_profile_has_env_keys(self):
        from herdr_review.config import ConfigError
        run_dir = make_run(self.root, self.repo, reviewers=("claude-opus",))
        with mock.patch("herdr_review.runner.load_config", side_effect=ConfigError(["nope"])):
            r = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None)
            with self.assertRaises(RunnerError) as ctx:
                r.start_reviewers()
        self.assertIn("claude-opus", str(ctx.exception))
        self.assertIn("env", str(ctx.exception).lower())
        self.assertEqual(self.herdr.calls_named("tab_create"), [])

    def test_unavailable_config_ok_when_profile_has_no_env(self):
        from herdr_review.config import ConfigError
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        with mock.patch("herdr_review.runner.load_config", side_effect=ConfigError(["nope"])):
            r = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None)
            out = r.start_reviewers()
        self.assertEqual(out["agents"]["hrtest-codex"]["state"], "working")

    def test_mcp_dialog_fails_the_reviewer_with_the_reason(self):
        run_dir = make_run(self.root, self.repo, reviewers=("claude-opus",))
        self.herdr.start_errors["hrtest-claude-opus"] = ("agent_not_ready", "blocked during startup")
        self.herdr.screens["hrtest-claude-opus"] = "2 new MCP servers found in this project\n❯ [✔] one\n  [✔] two\n"
        self.herdr.pane_screens["w1:p2"] = "2 new MCP servers found in this project\n"
        out = self.runner(run_dir).start_reviewers()
        a = out["agents"]["hrtest-claude-opus"]
        self.assertEqual(a["state"], "failed")
        self.assertIn("enableAllProjectMcpServers", a["reason"])
        self.assertEqual(self.herdr.calls_named("agent_send_keys"), [])
        self.assertEqual(self.herdr.calls_named("agent_prompt"), [])
        status = json.loads((run_dir / "status.json").read_text())
        self.assertIn("MCP servers found", status["agents"]["hrtest-claude-opus"]["last_screen"])
        self.assertIn(("tab_rename", "w1:t2", "rv-hrtest: claude-opus ✗"), self.herdr.calls)

    def test_the_dialog_for_a_new_directory_fails_the_reviewer_with_the_reason(self):
        run_dir = make_run(self.root, self.repo, reviewers=("claude-opus",))
        self.herdr.start_errors["hrtest-claude-opus"] = ("agent_not_ready", "blocked during startup")
        self.herdr.screens["hrtest-claude-opus"] = CLAUDE_ADD_DIR
        self.herdr.pane_screens["w1:p2"] = CLAUDE_ADD_DIR
        out = self.runner(run_dir).start_reviewers()
        a = out["agents"]["hrtest-claude-opus"]
        self.assertEqual((a["state"], a["reason"]), ("failed", ADD_DIR_REFUSAL))
        self.assertEqual(self.herdr.calls_named("agent_send_keys"), [])
        self.assertEqual(self.herdr.calls_named("agent_prompt"), [])
        status = json.loads((run_dir / "status.json").read_text())
        self.assertIn("Adding a new directory", status["agents"]["hrtest-claude-opus"]["last_screen"])
        self.assertIn(("tab_rename", "w1:t2", "rv-hrtest: claude-opus ✗"), self.herdr.calls)

    def test_an_mcp_dialog_herdr_calls_idle_fails_the_reviewer_without_a_key(self):
        for i, screen in enumerate((MCP_ONE, MCP_MANY)):
            with self.subTest(screen=screen.splitlines()[0]):
                herdr = FakeHerdr()                                  # agent start succeeds
                herdr.screens["hrtest-claude-opus"] = screen
                herdr.pane_screens["w1:p2"] = screen
                run_dir = make_run(self.root / str(i), self.repo, reviewers=("claude-opus",))
                out = Runner(run_dir, herdr=herdr, poll_sec=0, sleep=lambda s: None).start_reviewers()
                a = out["agents"]["hrtest-claude-opus"]
                self.assertEqual((a["state"], a["reason"]), ("failed", MCP_REFUSAL))
                self.assertEqual(herdr.calls_named("agent_send_keys"), [])
                self.assertEqual(herdr.calls_named("agent_prompt"), [])
                status = json.loads((run_dir / "status.json").read_text())
                self.assertIn("MCP server", status["agents"]["hrtest-claude-opus"]["last_screen"])

    def test_an_mcp_dialog_a_narrow_pane_wraps_fails_the_reviewer_without_a_prompt(self):
        run_dir = make_run(self.root, self.repo, layout="grid", reviewers=("claude-opus",))
        self.herdr.screens["hrtest-claude-opus"] = MCP_MANY_NARROW             # agent start succeeds
        self.herdr.pane_screens["w1:p2"] = MCP_MANY_NARROW
        out = self.runner(run_dir).start_reviewers()
        a = out["agents"]["hrtest-claude-opus"]
        self.assertEqual((a["state"], a["reason"]), ("failed", MCP_REFUSAL))
        self.assertEqual(self.herdr.calls_named("agent_send_keys"), [])
        self.assertEqual(self.herdr.calls_named("agent_prompt"), [])

    def test_a_screen_herdr_cannot_read_after_the_start_gets_no_prompt(self):
        run_dir = make_run(self.root, self.repo, reviewers=("claude-opus",))
        self.herdr.reads["hrtest-claude-opus"] = [None, None]                  # agent start succeeds, both looks fail
        out = self.runner(run_dir).start_reviewers()
        a = out["agents"]["hrtest-claude-opus"]
        self.assertEqual((a["state"], a["reason"]), ("blocked-start", MCP_UNCHECKED))
        self.assertEqual(self.herdr.calls_named("agent_prompt"), [])
        self.assertEqual(self.herdr.calls_named("agent_send_keys"), [])
        self.assertIn(("tab_rename", "w1:t2", "rv-hrtest: claude-opus ❓"), self.herdr.calls)

    def test_one_failed_read_after_the_start_is_read_again(self):
        run_dir = make_run(self.root, self.repo, reviewers=("claude-opus",))
        self.herdr.reads["hrtest-claude-opus"] = [None, CLAUDE_IDLE]
        out = self.runner(run_dir).start_reviewers()
        self.assertEqual(len(self.herdr.calls_named("agent_read")), 2)
        self.assertEqual(out["agents"]["hrtest-claude-opus"]["state"], "working")
        self.assertEqual([c[1] for c in self.herdr.calls_named("agent_prompt")], ["hrtest-claude-opus"])

    def test_codex_trust_dialog_resolved_then_prompted(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        self.herdr.start_errors["hrtest-codex"] = ("agent_not_ready", "blocked during startup")
        self.herdr.screens["hrtest-codex"] = "Trust this folder?\n› 1. Trust and continue\n  2. Quit\n"
        out = self.runner(run_dir).start_reviewers()
        self.assertEqual(out["agents"]["hrtest-codex"]["state"], "working")
        self.assertIn(("agent_send_keys", "hrtest-codex", ("enter",)), self.herdr.calls)

    def test_a_grid_pane_names_its_agent_and_leaves_the_index_lock_alone(self):
        run_dir = make_run(self.root, self.repo, layout="grid")
        self.runner(run_dir).start_reviewers()
        envs = [s[5] for s in self.herdr.calls_named("pane_split")]
        self.assertEqual(sorted(e["HERDR_REVIEW_AGENT"] for e in envs), ["hrtest-claude-opus", "hrtest-codex", "hrtest-gemini"])
        self.assertEqual({e["GIT_OPTIONAL_LOCKS"] for e in envs}, {"0"})

    def test_a_profile_may_set_git_optional_locks_but_never_the_agent_name(self):
        self.cfg.profiles["codex"].env = {"GIT_OPTIONAL_LOCKS": "1", "HERDR_REVIEW_AGENT": "someone-else"}
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        self.runner(run_dir).start_reviewers()
        env = self.herdr.calls_named("tab_create")[0][4]
        self.assertEqual((env["GIT_OPTIONAL_LOCKS"], env["HERDR_REVIEW_AGENT"]), ("1", "hrtest-codex"))

    def test_the_fixer_names_itself_and_leaves_the_index_lock_alone(self):
        run_dir = make_run(self.root, self.repo)
        self.runner(run_dir).start_fixer()
        env = self.herdr.calls_named("tab_create")[-1][4]
        self.assertEqual((env["GIT_OPTIONAL_LOCKS"], env["HERDR_REVIEW_AGENT"]), ("0", "hrtest-fixer"))

    def test_an_opencode_reviewer_reads_the_runs_session_config(self):
        run_dir = make_run(self.root, self.repo, reviewers=("mimo", "codex"))
        self.runner(run_dir).start_reviewers()
        tabs = self.herdr.calls_named("tab_create")
        self.assertEqual(tabs[0][4], {"HERDR_REVIEW_RUN": str(run_dir), "GIT_OPTIONAL_LOCKS": "0",
                                      "OPENCODE_CONFIG": str(run_dir / "opencode.json"),
                                      "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                                      "OPENCODE_CONFIG_CONTENT": MIMO_CONFIG, "HERDR_REVIEW_AGENT": "hrtest-mimo"})
        self.assertEqual(list(tabs[0][4]), ["HERDR_REVIEW_RUN", "GIT_OPTIONAL_LOCKS", "OPENCODE_CONFIG",
                                            "OPENCODE_DISABLE_PROJECT_CONFIG", "OPENCODE_CONFIG_CONTENT",
                                            "HERDR_REVIEW_AGENT"])
        self.assertNotIn("OPENCODE_CONFIG", tabs[1][4])          # codex gets nothing of OpenCode's
        self.assertNotIn("OPENCODE_DISABLE_PROJECT_CONFIG", tabs[1][4])

    def test_a_profile_may_let_the_repositorys_opencode_config_apply(self):
        self.cfg.profiles["mimo"].env = {"OPENCODE_DISABLE_PROJECT_CONFIG": "0"}
        run_dir = make_run(self.root, self.repo, reviewers=("mimo",))
        self.runner(run_dir).start_reviewers()
        self.assertEqual(self.herdr.calls_named("tab_create")[0][4]["OPENCODE_DISABLE_PROJECT_CONFIG"], "0")

    def test_an_opencode_reviewer_in_the_grid_reads_it_too(self):
        run_dir = make_run(self.root, self.repo, layout="grid", reviewers=("mimo", "codex"))
        self.runner(run_dir).start_reviewers()
        envs = {e["HERDR_REVIEW_AGENT"]: e for e in (s[5] for s in self.herdr.calls_named("pane_split")) if "HERDR_REVIEW_AGENT" in e}
        self.assertEqual(envs["hrtest-mimo"]["OPENCODE_CONFIG"], str(run_dir / "opencode.json"))
        self.assertNotIn("OPENCODE_CONFIG", envs["hrtest-codex"])

    def test_a_profiles_own_opencode_config_replaces_the_runs(self):
        self.cfg.profiles["mimo"].env = {"OPENCODE_CONFIG": "/home/me/opencode-review.json"}
        run_dir = make_run(self.root, self.repo, reviewers=("mimo",))
        self.runner(run_dir).start_reviewers()
        self.assertEqual(self.herdr.calls_named("tab_create")[0][4]["OPENCODE_CONFIG"], "/home/me/opencode-review.json")

    def test_a_reviewer_expands_a_variable_to_its_launch_value_not_the_orchestrators(self):
        raw = {**RAW, "profiles": {**RAW["profiles"], "mimo": {"kind": "opencode", "env": {"OPENCODE_CONFIG": "${OPENCODE_CONFIG}"}}}}
        run_dir = make_run(self.root, self.repo, reviewers=("mimo",))
        tab_env = {"OPENCODE_CONFIG": str(run_dir / "opencode.json"), "HERDR_REVIEW_LAUNCH_ENV_OPENCODE_CONFIG": "/home/me/reviewer.json"}

        def load_config(path=None, environ=os.environ):
            return parse_config(raw, environ)

        with mock.patch.dict(os.environ, tab_env), mock.patch("herdr_review.runner.load_config", side_effect=load_config):
            self.runner(run_dir).start_reviewers()
        self.assertEqual(self.herdr.calls_named("tab_create")[0][4]["OPENCODE_CONFIG"], "/home/me/reviewer.json")

    def test_an_opencode_fixer_reads_the_runs_session_config(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",), fixer="mimo")
        self.runner(run_dir).start_fixer()
        env = self.herdr.calls_named("tab_create")[-1][4]
        self.assertEqual((env["OPENCODE_CONFIG"], env["HERDR_REVIEW_AGENT"]), (str(run_dir / "opencode.json"), "hrtest-fixer"))
        self.assertEqual(self.herdr.calls_named("agent_start")[-1][2], "opencode")


class PromptFailFixerTest(RunnerBase):
    def setUp(self):
        super().setUp()
        self.run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        self.r = self.runner(self.run_dir)
        self.r.start_reviewers()

    def test_prompt_retry_counts_and_file_prompt(self):
        out = self.r.prompt("hrtest-codex", retry=True)
        self.assertEqual(out["state"], "working")
        self.assertEqual(self.r.status.agent("hrtest-codex")["retries"], 1)
        self.assertEqual(self.r.status.agent("hrtest-codex")["collect_retries"], 0)
        self.assertEqual(self.herdr.calls_named("agent_prompt")[-1][2], f"Read {(self.run_dir / 'prompts' / 'codex.md').resolve()} and follow it exactly.")
        extra = self.run_dir / "extra.md"
        extra.write_text("task\n")
        self.r.prompt("hrtest-codex", file=str(extra))
        self.assertEqual(self.herdr.calls_named("agent_prompt")[-1][2], f"Read {extra.resolve()} and follow it exactly.")
        with self.assertRaises(RunnerError):
            self.r.prompt("hrtest-nobody")
        with self.assertRaises(RunnerError) as ctx:
            self.r.prompt("hrtest-codex", file=str(self.run_dir / "missing.md"))
        self.assertIn("not found", str(ctx.exception))

    def test_prompt_refuses_a_collected_reviewer(self):
        self.r.status.set_agent_state("hrtest-codex", "collected")
        before = len(self.herdr.calls_named("agent_prompt"))
        for kwargs in ({}, {"retry": True}):
            with self.assertRaises(RunnerError) as ctx:
                self.r.prompt("hrtest-codex", **kwargs)
            self.assertIn("would discard that review", str(ctx.exception))
        a = self.r.status.agent("hrtest-codex")
        self.assertEqual((a["state"], a["retries"]), ("collected", 0))
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), before)

    def test_prompt_revives_a_failed_agent_and_logs_it(self):
        self.r.fail("hrtest-codex", "quota exceeded")
        out = self.r.prompt("hrtest-codex")
        self.assertEqual(out["state"], "working")
        self.assertIn("hrtest-codex: prompted while failed (manual revival)", (self.run_dir / "runner.log").read_text())

    def test_fail_records_reason_and_screen(self):
        self.herdr.pane_screens["w1:p2"] = "Error: quota exceeded\n"
        out = self.r.fail("hrtest-codex", "quota exceeded")
        self.assertEqual(out, {"name": "hrtest-codex", "state": "failed"})
        a = self.r.status.agent("hrtest-codex")
        self.assertEqual(a["reason"], "quota exceeded")
        self.assertIn("quota", a["last_screen"])
        self.assertIn(("tab_rename", "w1:t2", "rv-hrtest: codex ✗"), self.herdr.calls)

    def test_start_fixer_tabs_layout(self):
        out = self.r.start_fixer()
        self.assertEqual(out["name"], "hrtest-fixer")
        self.assertEqual(out["state"], "idle")
        self.assertEqual(self.herdr.calls_named("tab_create")[-1][3], "rv-hrtest: fixer")
        self.assertEqual(self.herdr.calls_named("agent_start")[-1][1:], ("hrtest-fixer", "codex", "w1:p3", ["-m", "gpt-5.5"]))
        self.assertEqual(self.r.status.data["phase"], "fixing")
        self.assertEqual(self.r.status.agent("hrtest-fixer")["role"], "fixer")
        with self.assertRaises(RunnerError):
            self.r.prompt("hrtest-fixer")          # the fixer needs --file
        task = self.run_dir / "fix-auto.md"
        task.write_text("fix\n")
        self.r.prompt("hrtest-fixer", file=str(task))
        self.assertEqual(self.r.status.agent("hrtest-fixer")["state"], "working")
        with self.assertRaises(RunnerError):
            self.r.start_fixer()                   # already started

    def test_an_mcp_dialog_herdr_calls_idle_fails_the_fixer_without_a_key(self):
        run_dir = make_run(self.root / "claude-fixer", self.repo, reviewers=("codex",), fixer="claude-opus")
        herdr = FakeHerdr()
        herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
        r = Runner(run_dir, herdr=herdr, poll_sec=0, sleep=lambda s: None)
        r.start_reviewers()
        herdr.screens["hrtest-fixer"] = MCP_MANY                    # agent start succeeds
        herdr.pane_screens["w1:p3"] = MCP_MANY
        out = r.start_fixer()
        self.assertEqual((out["state"], out["reason"]), ("failed", MCP_REFUSAL))
        self.assertEqual(herdr.calls_named("agent_send_keys"), [])
        self.assertEqual([c for c in herdr.calls_named("agent_prompt") if c[1] == "hrtest-fixer"], [])
        self.assertIn("MCP servers found", r.status.agent("hrtest-fixer")["last_screen"])

    def test_a_screen_herdr_cannot_read_after_the_start_leaves_the_fixer_blocked(self):
        self.herdr.reads["hrtest-fixer"] = [None, None]                        # agent start succeeds, both looks fail
        out = self.r.start_fixer()
        self.assertEqual((out["state"], out["reason"]), ("blocked-start", MCP_UNCHECKED))
        self.assertEqual([c for c in self.herdr.calls_named("agent_prompt") if c[1] == "hrtest-fixer"], [])
        self.assertEqual(self.herdr.calls_named("agent_send_keys"), [])

    def test_one_failed_read_after_the_fixer_starts_is_read_again(self):
        self.herdr.reads["hrtest-fixer"] = [None, CLAUDE_IDLE]
        out = self.r.start_fixer()
        self.assertEqual(len([c for c in self.herdr.calls_named("agent_read") if c[1] == "hrtest-fixer"]), 2)
        self.assertEqual(out["state"], "idle")                                 # ready for its first task, as usual

    def test_fixer_tab_is_marked_only_after_it_finishes_a_task(self):
        self.r.start_fixer()
        tab = self.r.status.agent("hrtest-fixer")["tab"]
        self.assertNotIn(("tab_rename", tab, "rv-hrtest: fixer ✓"), self.herdr.calls)
        task = self.run_dir / "fix-auto.md"
        task.write_text("fix\n")
        self.r.prompt("hrtest-fixer", file=str(task))
        self.assertIn(("tab_rename", tab, "rv-hrtest: fixer ⏳"), self.herdr.calls)
        self.r._set_state("hrtest-fixer", "done")
        self.assertIn(("tab_rename", tab, "rv-hrtest: fixer ✓"), self.herdr.calls)

    def test_fixer_stalled_prompt_does_not_get_checkmark_on_idle_for_first_or_second_task(self):
        self.r.start_fixer()
        tab = self.r.status.agent("hrtest-fixer")["tab"]
        task1 = self.run_dir / "fix-auto.md"
        task1.write_text("fix 1\n", encoding="utf-8")
        task2 = self.run_dir / "fix-1.md"
        task2.write_text("fix 2\n", encoding="utf-8")

        # Task 1: prompt stalls -> wait observes idle -> NO checkmark
        self.herdr.prompt_errors["hrtest-fixer"] = ("agent_prompt_stalled", "no activity")
        out1 = self.r.prompt("hrtest-fixer", file=str(task1))
        self.assertEqual(out1["state"], "prompt_stalled")
        self.assertFalse(self.r.status.agent("hrtest-fixer")["prompt_confirmed"])
        self.assertEqual(self.herdr.tab_labels[tab], "rv-hrtest: fixer ⏳")

        self.herdr.agent_status["hrtest-fixer"] = ["idle"]
        self.r.wait(agent="hrtest-fixer", checkin_sec=0)
        self.assertEqual(self.r.status.agent("hrtest-fixer")["state"], "idle")
        self.assertFalse(self.r.status.agent("hrtest-fixer")["prompt_confirmed"])
        self.assertEqual(self.herdr.tab_labels[tab], "rv-hrtest: fixer")

        # Once wait observes working after a stall, prompt_confirmed becomes True -> done gets checkmark
        self.herdr.agent_status["hrtest-fixer"] = ["working"]
        self.r.wait(agent="hrtest-fixer", checkin_sec=0)
        self.assertTrue(self.r.status.agent("hrtest-fixer")["prompt_confirmed"])
        self.assertEqual(self.herdr.tab_labels[tab], "rv-hrtest: fixer ⏳")

        self.herdr.agent_status["hrtest-fixer"] = ["done"]
        self.r.wait(agent="hrtest-fixer", checkin_sec=0)
        self.assertEqual(self.herdr.tab_labels[tab], "rv-hrtest: fixer ✓")

        # Task 2 (prompted is already True): prompt stalls -> wait observes idle -> NO checkmark
        self.herdr.prompt_errors["hrtest-fixer"] = ("agent_prompt_stalled", "no activity")
        out2 = self.r.prompt("hrtest-fixer", file=str(task2))
        self.assertEqual(out2["state"], "prompt_stalled")
        self.assertFalse(self.r.status.agent("hrtest-fixer")["prompt_confirmed"])
        self.assertEqual(self.herdr.tab_labels[tab], "rv-hrtest: fixer ⏳")

        self.herdr.agent_status["hrtest-fixer"] = ["idle"]
        self.r.wait(agent="hrtest-fixer", checkin_sec=0)
        self.assertEqual(self.r.status.agent("hrtest-fixer")["state"], "idle")
        self.assertFalse(self.r.status.agent("hrtest-fixer")["prompt_confirmed"])
        self.assertEqual(self.herdr.tab_labels[tab], "rv-hrtest: fixer")

        # Retry succeeds -> done gets checkmark
        self.herdr.prompt_errors.pop("hrtest-fixer", None)
        out2_retry = self.r.prompt("hrtest-fixer", file=str(task2), retry=True)
        self.assertEqual(out2_retry["state"], "working")
        self.assertTrue(self.r.status.agent("hrtest-fixer")["prompt_confirmed"])
        self.herdr.agent_status["hrtest-fixer"] = ["done"]
        self.r.wait(agent="hrtest-fixer", checkin_sec=0)
        self.assertEqual(self.herdr.tab_labels[tab], "rv-hrtest: fixer ✓")

        # Backward compatibility when legacy status.json omits prompt_confirmed
        self.r.status.agent("hrtest-fixer").pop("prompt_confirmed", None)
        self.assertEqual(self.r._label("hrtest-fixer", "done"), "rv-hrtest: fixer ✓")

        # Confirm dialog observed on an agy fixer after stall also flips prompt_confirmed to True
        agy_dir = make_run(self.root / "agy-fixer-confirm-label", self.repo, reviewers=("codex",), fixer="agy")
        herdr_agy = FakeHerdr()
        herdr_agy.tab_labels["w1:t1"] = "rv-hrtest: orch"
        write_agy_state(agy_dir, "hrtest-fixer", agent_state="idle", context_window=1000000, seq=1)
        herdr_agy.screens["hrtest-fixer"] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        clock_agy = FakeClock()
        ra = Runner(agy_dir, herdr=herdr_agy, poll_sec=0, clock=clock_agy, sleep=clock_agy.sleep)
        ra.start_reviewers()
        ra.start_fixer()
        fx_tab = ra.status.agent("hrtest-fixer")["tab"]
        fx_task = agy_dir / "fix-auto.md"
        fx_task.write_text("fix\n", encoding="utf-8")
        # Both initial prompt and in-place retry stay idle -> prompt_stalled, prompt_confirmed=False
        ra.prompt("hrtest-fixer", file=str(fx_task))
        self.assertEqual(ra.status.agent("hrtest-fixer")["state"], "prompt_stalled")
        self.assertFalse(ra.status.agent("hrtest-fixer")["prompt_confirmed"])
        # Wait observes confirm dialog -> blocked, prompt_confirmed flips True
        write_agy_state(agy_dir, "hrtest-fixer", agent_state="tool_use", confirm=True, context_window=1000000, seq=2)
        herdr_agy.agent_status["hrtest-fixer"] = ["done"]
        ra.wait(agent="hrtest-fixer", checkin_sec=0)
        self.assertEqual(ra.status.agent("hrtest-fixer")["state"], "blocked")
        self.assertTrue(ra.status.agent("hrtest-fixer")["prompt_confirmed"])
        # Dialog answered and fixer settles -> checkmark appears
        write_agy_state(agy_dir, "hrtest-fixer", agent_state="idle", context_window=1000000, seq=3)
        herdr_agy.agent_status["hrtest-fixer"] = ["done"]
        ra.wait(agent="hrtest-fixer", checkin_sec=0)
        self.assertEqual(herdr_agy.tab_labels[fx_tab], "rv-hrtest: fixer ✓")

    def test_reviewer_in_done_stays_unmarked_until_collect(self):
        tab = self.r.status.agent("hrtest-codex")["tab"]
        self.r._set_state("hrtest-codex", "done")
        self.assertIn(("tab_rename", tab, "rv-hrtest: codex"), self.herdr.calls)

    def test_start_fixer_grid_layout(self):
        run_dir = make_run(self.root / "g", self.repo, layout="grid", reviewers=("codex",))
        r = Runner(run_dir, herdr=FakeHerdr(), poll_sec=0, sleep=lambda s: None)
        r.start_reviewers()
        out = r.start_fixer()
        self.assertEqual(r.herdr.calls_named("pane_split")[-1][1:4], ("w1:p1", "down", 0.5))
        self.assertEqual(out["pane"], "w1:p3")
        self.assertIn(("pane_rename", "w1:p3", "rv-hrtest: fixer ⏳"), r.herdr.calls)

    def test_start_fixer_malformed_tab_response_raises_runner_error(self):
        self.herdr.tab_create = lambda *a, **k: HerdrResult(True, 0, result={"tab": {}})
        with self.assertRaises(RunnerError) as ctx:
            self.r.start_fixer()
        self.assertIn("unexpected `tab create` response", str(ctx.exception))

    def test_start_fixer_malformed_pane_response_raises_runner_error(self):
        run_dir = make_run(self.root / "g", self.repo, layout="grid", reviewers=("codex",))
        r = Runner(run_dir, herdr=FakeHerdr(), poll_sec=0, sleep=lambda s: None)
        r.start_reviewers()
        r.herdr.pane_split = lambda *a, **k: HerdrResult(True, 0, result={"pane": {}})
        with self.assertRaises(RunnerError) as ctx:
            r.start_fixer()
        self.assertIn("unexpected `pane split` response", str(ctx.exception))

    def test_notify_and_phase(self):
        out = self.r.notify("herdr-review: нужен ответ", body="1/2: x", sound="request")
        self.assertEqual(out, {"shown": True, "reason": "shown"})
        self.assertTrue(self.r.status.data["waiting_for_user"])
        self.assertIn(("notification_show", "herdr-review: нужен ответ", "1/2: x", "request"), self.herdr.calls)
        self.assertIn(("tab_rename", "w1:t1", "rv-hrtest: orch ❓"), self.herdr.calls)
        out = self.r.phase("disputed")
        self.assertEqual(out, {"phase": "disputed"})
        self.assertFalse(self.r.status.data["waiting_for_user"])
        self.assertIn(("tab_rename", "w1:t1", "rv-hrtest: orch"), self.herdr.calls)
        with self.assertRaises(RunnerError):
            self.r.phase("bogus")
        with self.assertRaises(RunnerError):
            self.r.phase("finished")
        with self.assertRaises(RunnerError) as ctx:
            self.r.phase("aborted")
        self.assertIn("set by launch", str(ctx.exception))

    def test_autodecide_switches_the_run_and_clears_the_question(self):
        self.r.notify("herdr-review: нужен ответ", body="1/2: x", sound="request")
        out = self.r.autodecide()
        self.assertTrue(out["autodecide"])
        self.assertFalse(out["was"])
        self.assertTrue(out["switched_at"])
        self.assertTrue(self.r.status.data["autodecide"])
        self.assertEqual(self.r.status.data["autodecide_switched_at"], out["switched_at"])
        self.assertFalse(self.r.status.data["waiting_for_user"])
        self.assertIn(("tab_rename", "w1:t1", "rv-hrtest: orch"), self.herdr.calls)

    def test_autodecide_from_another_process_survives_a_later_save(self):
        holder = self.r                                    # loaded its snapshot in setUp, as `run wait` does
        switcher = self.runner(self.run_dir)               # the user's own `run autodecide`
        switched = switcher.autodecide()
        holder.phase("aggregating")                        # an unrelated change, saved afterwards
        on_disk = json.loads((self.run_dir / "status.json").read_text())
        self.assertTrue(on_disk["autodecide"])
        self.assertEqual(on_disk["autodecide_switched_at"], switched["switched_at"])
        self.assertEqual(on_disk["phase"], "aggregating")
        self.assertIn("hrtest-codex", on_disk["agents"])
        self.assertTrue(holder.status.data["autodecide"])  # and it now sees the switch

    def test_autodecide_twice_keeps_the_first_switch(self):
        first = self.r.autodecide()
        second = self.r.autodecide()
        self.assertFalse(first["was"])
        self.assertTrue(second["was"])
        self.assertEqual(second["switched_at"], first["switched_at"])

    def test_semantic_tab_labels_for_reviewers_fixer_and_orchestrator_tabs_and_grid(self):
        # Tabs layout with tab_title in run.json and tab_label on orchestrator
        run_dir = make_run(self.root / "sem-tabs", self.repo, layout="tabs", reviewers=("claude-opus", "codex"))
        run_data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        run_data["tab_title"] = "auth-retry"
        (run_dir / "run.json").write_text(json.dumps(run_data), encoding="utf-8")
        st = RunStatus.load(run_dir)
        st.set("orchestrator", {
            "name": "hrtest-orch", "profile": "claude-opus", "kind": "claude",
            "tab": "w1:t1", "pane": "w1:p1", "tab_label": "rv auth-retry: orch", "terminal_id": "term_orch",
        })
        st.save()
        herdr = FakeHerdr()
        herdr.tab_labels["w1:t1"] = "rv auth-retry: orch"
        herdr.pane_terminals["w1:p1"] = "term_orch"
        herdr.pane_tabs["w1:p1"] = "w1:t1"
        r = Runner(run_dir, herdr=herdr, poll_sec=0, sleep=lambda s: None)

        r.start_reviewers()
        self.assertEqual([c[3] for c in herdr.calls_named("tab_create")], ["rv auth-retry: claude-opus", "rv auth-retry: codex"])
        self.assertEqual(herdr.tab_labels["w1:t2"], "rv auth-retry: claude-opus ⏳")
        self.assertEqual(herdr.tab_labels["w1:t3"], "rv auth-retry: codex ⏳")
        disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(disk["agents"]["hrtest-claude-opus"]["tab_label"], "rv auth-retry: claude-opus")
        self.assertEqual(disk["agents"]["hrtest-claude-opus"]["terminal_id"], "term_fake_2")

        r.start_fixer()
        self.assertEqual(herdr.calls_named("tab_create")[-1][3], "rv auth-retry: fixer")
        disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(disk["agents"]["hrtest-fixer"]["tab_label"], "rv auth-retry: fixer")
        self.assertEqual(disk["agents"]["hrtest-fixer"]["terminal_id"], "term_fake_4")

        r.notify("q", sound="request")
        self.assertEqual(herdr.tab_labels["w1:t1"], "rv auth-retry: orch ❓")
        r.phase("disputed")
        self.assertEqual(herdr.tab_labels["w1:t1"], "rv auth-retry: orch")
        r.finish([])
        self.assertEqual(herdr.tab_labels["w1:t1"], "rv auth-retry: orch ✓")
        self.assertEqual(
            herdr.calls_named("notification_show")[-1],
            ("notification_show", "herdr-review: готово", "auth-retry: отзывов 0, коммитов 0", "done"),
        )

        # Grid layout stores tab_label and renames panes with semantic format
        grid_dir = make_run(self.root / "sem-grid", self.repo, layout="grid", reviewers=("codex",))
        grid_run = json.loads((grid_dir / "run.json").read_text(encoding="utf-8"))
        grid_run["tab_title"] = "auth-retry"
        (grid_dir / "run.json").write_text(json.dumps(grid_run), encoding="utf-8")
        herdr_g = FakeHerdr()
        herdr_g.tab_labels["w1:t1"] = "rv auth-retry: orch"
        rg = Runner(grid_dir, herdr=herdr_g, poll_sec=0, sleep=lambda s: None)
        rg.start_reviewers()
        self.assertIn(("pane_rename", "w1:p2", "rv auth-retry: codex ⏳"), herdr_g.calls)
        rg.start_fixer()
        self.assertIn(("pane_rename", "w1:p3", "rv auth-retry: fixer ⏳"), herdr_g.calls)
        grid_disk = json.loads((grid_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(grid_disk["agents"]["hrtest-codex"]["tab_label"], "rv auth-retry: codex")
        self.assertEqual(grid_disk["agents"]["hrtest-fixer"]["tab_label"], "rv auth-retry: fixer")

    def test_orchestrator_tab_renamed_by_hand_keeps_name_and_stays_open(self):
        self.herdr.tab_labels["w1:t1"] = "my review"
        self.herdr.calls.clear()

        out_notify = self.r.notify("herdr-review: нужен ответ", body="1/2: x", sound="request")
        self.assertEqual(out_notify, {"shown": True, "reason": "shown"})
        self.assertTrue(self.r.status.data["waiting_for_user"])
        self.assertIn(("notification_show", "herdr-review: нужен ответ", "1/2: x", "request"), self.herdr.calls)
        self.assertEqual(self.herdr.tab_labels["w1:t1"], "my review")

        self.r.phase("disputed")
        self.assertEqual(self.herdr.tab_labels["w1:t1"], "my review")

        self.r.autodecide()
        self.assertEqual(self.herdr.tab_labels["w1:t1"], "my review")

        self.r.finish([])
        self.assertEqual(self.herdr.tab_labels["w1:t1"], "my review")
        self.assertEqual([c for c in self.herdr.calls_named("tab_rename") if c[1] == "w1:t1"], [])

        closed = self.r.close()
        self.assertEqual(closed["left_open"], ["w1:t1"])
        self.assertEqual(closed["closed"], ["w1:t2"])
        self.assertEqual(closed["failed"], {})

    def test_reviewer_tab_renamed_by_hand_keeps_name_and_stays_open(self):
        self.herdr.tab_labels["w1:t2"] = "my reviewer"
        self.herdr.calls.clear()

        out = self.r.fail("hrtest-codex", "stopped")
        self.assertEqual(out, {"name": "hrtest-codex", "state": "failed"})
        disk = json.loads((self.run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(disk["agents"]["hrtest-codex"]["state"], "failed")
        self.assertEqual(self.herdr.tab_labels["w1:t2"], "my reviewer")
        self.assertEqual(self.herdr.calls_named("tab_rename"), [])

        self.r.finish([])
        closed = self.r.close()
        self.assertEqual(closed["left_open"], ["w1:t2"])
        self.assertEqual(closed["closed"], ["w1:t1"])
        self.assertEqual(closed["failed"], {})

    def test_relabel_skips_rename_when_tab_get_times_out(self):
        self.herdr.calls.clear()
        orig_tab_get = self.herdr.tab_get
        self.herdr.tab_get = lambda tab: HerdrResult(False, 124, error_code="timeout", message="herdr call timed out")
        try:
            out = self.r.fail("hrtest-codex", "stopped")
        finally:
            self.herdr.tab_get = orig_tab_get

        self.assertEqual(out, {"name": "hrtest-codex", "state": "failed"})
        disk = json.loads((self.run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(disk["agents"]["hrtest-codex"]["state"], "failed")
        self.assertEqual(self.herdr.calls_named("tab_rename"), [])
        self.assertIn("not renamed", (self.run_dir / "runner.log").read_text(encoding="utf-8"))


class CheckReviewFileTest(unittest.TestCase):
    def test_check_review_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "r.md"
            self.assertEqual(check_review_file(p), (False, "file missing"))
            p.write_text("  \n")
            self.assertEqual(check_review_file(p), (False, "file empty"))
            p.write_text("### Strengths\n### Critical Issues\n### Important Issues\n")
            ok, why = check_review_file(p)
            self.assertFalse(ok)
            self.assertIn("### Minor Issues", why)
            self.assertIn("### Assessment", why)
            p.write_text("### Strengths\nx\n### Critical Issues\nNone.\n### Important Issues\nNone.\n### Minor Issues\nNone.\n### Assessment\nReady: Yes\n")
            self.assertEqual(check_review_file(p), (True, ""))

    def test_a_review_without_strengths_is_still_valid(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "r.md"
            p.write_text("### Critical Issues\nNone.\n### Important Issues\nNone.\n### Minor Issues\nNone.\n### Assessment\n**Ready to merge:** Yes\n")
            self.assertEqual(check_review_file(p), (True, ""))

    def test_a_verbatim_copy_of_the_output_format_block_is_not_a_review(self):
        template = (PROMPTS_DIR / "reviewer.md").read_text(encoding="utf-8")
        block = "### Strengths" + template.split("### Strengths", 1)[1].split("\n## Rules", 1)[0]
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "r.md"
            p.write_text(block)
            ok, why = check_review_file(p)
            self.assertFalse(ok)
            self.assertIn("### Assessment", why)

    def test_an_assessment_of_blank_lines_is_not_a_review(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "r.md"
            p.write_text("### Strengths\nx\n### Critical Issues\nNone.\n### Important Issues\nNone.\n### Minor Issues\nNone.\n### Assessment\n\n   \n")
            ok, why = check_review_file(p)
            self.assertFalse(ok)
            self.assertIn("### Assessment", why)

    def test_check_review_file_ignores_heading_mentioned_mid_line(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "r.md"
            p.write_text(
                "### Strengths\nx\n"
                "some text mentions ### Critical Issues inline, not as a heading\n"
                "### Important Issues\nNone.\n### Minor Issues\nNone.\n### Assessment\nReady: Yes\n"
            )
            ok, why = check_review_file(p)
            self.assertFalse(ok)
            self.assertIn("### Critical Issues", why)


if __name__ == "__main__":
    unittest.main()
