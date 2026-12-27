import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from herdr_review import agy
from herdr_review.config import ConfigError, parse_config
from herdr_review.herdr import HerdrResult
from herdr_review.pool import AgentPool, RunnerError, check_review_file, template_filler_lines
from herdr_review.status import RunStatus
from tests.unit.fakeherdr import FakeHerdr
from tests.unit.test_agy import FakeClock as AgyFakeClock
from tests.unit.test_dialogs import GROK_WAIT_SCREEN
from tests.unit.test_runner_start import RAW, make_repo, write_agy_state
from tests.unit.test_runner_wait import FakeClock, LiveWrappers, register_wrapper


def make_pool_run(
    root: Path,
    workdir: Path,
    *,
    run_kind: str | None = "review",
    run_id: str | None = None,
    reviewers: tuple[str, ...] = ("claude-opus", "codex"),
    layout: str = "tabs",
    checkin_sec: int = 300,
    herdr_session: str | None = None,
    herdr_socket_path: str | None = None,
    with_orchestrator: bool = True,
    phase: str | None = None,
) -> Path:
    default_id = {"review": "hrtest", "design-review": "drtest", "delegate": "dltest", None: "hrtest"}[run_kind]
    rid = run_id or default_id
    run_dir = root / "runs" / "proj" / f"20261203-100000-{rid}"
    (run_dir / "prompts").mkdir(parents=True)
    (run_dir / "reviews").mkdir()
    cfg = parse_config(RAW, {})

    def spec(profile: str, name: str) -> dict:
        pr = cfg.profiles[profile]
        return {"name": name, "profile": profile, "kind": pr.kind, "args": pr.args, "env_keys": sorted(pr.env)}

    run: dict = {
        "run_id": rid,
        "run_dir": str(run_dir),
        "repo": str(workdir),
        "project": "proj",
        "layout": layout,
        "checkin_sec": checkin_sec,
        "close_agents_on_finish": False,
        "workspace_id": "w1",
        "runner": "/opt/hr/bin/herdr-review",
        "started_at": "2026-12-03T10:00:00+0000",
    }
    if run_kind is not None:
        run["run_kind"] = run_kind
    if herdr_session is not None:
        run["herdr_session"] = herdr_session
    if herdr_socket_path is not None:
        run["herdr_socket_path"] = herdr_socket_path

    if run_kind == "delegate":
        profile = reviewers[0]
        run["worker"] = spec(profile, f"{rid}-{profile}")
    else:
        run["reviewers"] = [spec(p, f"{rid}-{p}") for p in reviewers]
        for p in reviewers:
            (run_dir / "prompts" / f"{p}.md").write_text(f"review prompt for {p}\n", encoding="utf-8")
    if with_orchestrator:
        run["orchestrator"] = spec("claude-opus", f"{rid}-orch")

    (run_dir / "run.json").write_text(json.dumps(run), encoding="utf-8")
    st = RunStatus.create(run_dir, run_id=rid, repo=str(workdir), layout=layout)
    if with_orchestrator:
        st.set("orchestrator", {"name": f"{rid}-orch", "profile": "claude-opus", "kind": "claude", "tab": "w1:t1", "pane": "w1:p1"})
    if phase is not None:
        st.set_phase(phase)
    return run_dir


class AgentPoolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = make_repo(self.root)
        self.herdr = FakeHerdr()
        self.cfg = parse_config(RAW, {})
        patcher = mock.patch("herdr_review.pool.load_config", return_value=self.cfg)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def make_pool(self, run_dir: Path, *, poll_sec: float = 0, clock=None, sleep=None, wall_clock=None) -> AgentPool:
        kwargs: dict = {"herdr": self.herdr, "poll_sec": poll_sec}
        if clock is not None:
            kwargs["clock"] = clock
        kwargs["sleep"] = sleep if sleep is not None else (lambda s: None)
        if wall_clock is not None:
            kwargs["wall_clock"] = wall_clock
        return AgentPool(run_dir, **kwargs)

    def test_tab_prefix_derived_from_run_kind_and_checked_in_close(self):
        dr_dir = make_pool_run(self.root / "dr", self.repo, run_kind="design-review", reviewers=("codex",), with_orchestrator=False)
        pool = self.make_pool(dr_dir)
        self.assertEqual(pool.run_kind, "design-review")
        self.assertEqual(pool.spec.tab_prefix, "dr")
        pool.start_reviewers_pool(record_tree_hash=False)
        self.assertEqual(self.herdr.calls_named("tab_create")[0][3], "dr-drtest: codex")
        self.assertEqual(self.herdr.tab_labels["w1:t2"], "dr-drtest: codex ⏳")
        self.assertEqual(pool._check_tab("w1:t2", "close"), "ours")

        # A tab carrying the code-review prefix rv- is foreign to a design-review run and must stay open.
        self.herdr.tab_labels["w1:t2"] = "rv-drtest: codex ⏳"
        self.assertEqual(pool._check_tab("w1:t2", "close"), "foreign")
        pool.status.set_phase("finished", allowed_phases=pool.spec.phases)
        out = pool.close()
        self.assertEqual(out["left_open"], ["w1:t2"])
        self.assertEqual(out["closed"], [])
        self.assertEqual(self.herdr.calls_named("tab_close"), [])

        # Legacy run without run_kind in run.json defaults to review (rv-).
        legacy_herdr = FakeHerdr()
        legacy_herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
        legacy_dir = make_pool_run(self.root / "legacy", self.repo, run_kind=None, reviewers=("codex",))
        legacy_pool = AgentPool(legacy_dir, herdr=legacy_herdr, poll_sec=0, sleep=lambda s: None)
        self.assertEqual(legacy_pool.run_kind, "review")
        self.assertEqual(legacy_pool.spec.tab_prefix, "rv")
        legacy_pool.start_reviewers_pool(record_tree_hash=True)
        self.assertEqual(legacy_herdr.tab_labels["w1:t2"], "rv-hrtest: codex ⏳")
        self.assertEqual(legacy_pool._check_tab("w1:t2", "close"), "ours")
        legacy_herdr.tab_labels["w1:t2"] = "dr-hrtest: codex ⏳"
        self.assertEqual(legacy_pool._check_tab("w1:t2", "close"), "foreign")

    def test_check_review_file_rejects_design_reviewer_placeholders(self):
        prompts_dir = self.root / "prompts_tpl"
        prompts_dir.mkdir()
        (prompts_dir / "terminal.md").write_text("Read {FILE} and follow it exactly.\n", encoding="utf-8")
        (prompts_dir / "reviewer.md").write_text(
            "### Assessment\n**Ready to merge:** [Yes / No / With fixes]\n**Reasoning:** [1-2 sentences]\n",
            encoding="utf-8",
        )
        (prompts_dir / "design-reviewer.md").write_text(
            "### Assessment\n**Ready to proceed:** [Yes / No / With fixes]\n**Reasoning:** [brief design assessment]\n",
            encoding="utf-8",
        )
        review = self.root / "design-codex.md"
        placeholder_only = (
            "### Strengths\nGood structure.\n"
            "### Critical Issues\nNone.\n"
            "### Important Issues\nNone.\n"
            "### Minor Issues\nNone.\n"
            "### Assessment\n"
            "**Ready to proceed:** [Yes / No / With fixes]\n"
            "**Reasoning:** [brief design assessment]\n"
        )
        review.write_text(placeholder_only, encoding="utf-8")

        with mock.patch("herdr_review.pool.PROMPTS_DIR", prompts_dir):
            self.assertIn("**Ready to proceed:** [Yes / No / With fixes]", template_filler_lines("design-reviewer.md"))
            # Against default reviewer.md, those lines would not be recognized as placeholders.
            self.assertEqual(check_review_file(review, template_name="reviewer.md"), (True, ""))
            # Against design-reviewer.md, they MUST be rejected.
            ok, why = check_review_file(review, template_name="design-reviewer.md")
            self.assertFalse(ok)
            self.assertIn("### Assessment", why)

            # Replacing placeholders with real content passes.
            review.write_text(
                "### Critical Issues\nNone.\n"
                "### Important Issues\nNone.\n"
                "### Minor Issues\nNone.\n"
                "### Assessment\n"
                "**Ready to proceed:** Yes\n"
                "**Reasoning:** Interfaces and failure modes are well-defined.\n",
                encoding="utf-8",
            )
            self.assertEqual(check_review_file(review, template_name="design-reviewer.md"), (True, ""))

            # Also verify collect_reviewers threads template_name and check_drift=False.
            dr_dir = make_pool_run(self.root / "dr_collect", self.repo, run_kind="design-review", reviewers=("codex",), with_orchestrator=False)
            pool = self.make_pool(dr_dir)
            pool.start_reviewers_pool(record_tree_hash=False)
            (dr_dir / "reviews" / "codex.md").write_text(placeholder_only, encoding="utf-8")
            pool.status.set_agent_state("drtest-codex", "done")
            out = pool.collect_reviewers(template_name="design-reviewer.md", check_drift=False)
            self.assertEqual(out["collected"], [])
            self.assertEqual(out["pending"], ["drtest-codex"])
            self.assertFalse(out["drift"])
            self.assertIn("### Assessment has no content", self.herdr.calls_named("agent_prompt")[-1][2])

    def test_wait_respects_checkin_sec_override(self):
        clock = FakeClock()
        run_dir = make_pool_run(self.root, self.repo, run_kind="design-review", reviewers=("codex",), checkin_sec=300, with_orchestrator=False)
        pool = self.make_pool(run_dir, poll_sec=5, clock=clock, sleep=clock.sleep)
        pool.start_reviewers_pool(record_tree_hash=False)
        self.herdr.agent_status["drtest-codex"] = ["working"]

        out = pool.wait(checkin_sec=10)
        self.assertEqual(out["reason"], "checkin")
        self.assertEqual(clock.t, 10)
        self.assertEqual(out["pending"], ["drtest-codex"])

        # Without override, falls back to run.json["checkin_sec"] (300 s).
        before = clock.t
        out = pool.wait()
        self.assertEqual(out["reason"], "checkin")
        self.assertEqual(clock.t - before, 300)

    def test_phase_validates_against_run_kind_phases(self):
        rv_dir = make_pool_run(self.root / "rv", self.repo, run_kind="review", reviewers=("codex",))
        rv_pool = self.make_pool(rv_dir)
        for bad in ("delegated", "failed", "bogus"):
            with self.subTest(kind="review", phase=bad), self.assertRaises(RunnerError):
                rv_pool.phase(bad)
        self.assertEqual(rv_pool.phase("fixing"), {"phase": "fixing"})

        dr_dir = make_pool_run(self.root / "dr", self.repo, run_kind="design-review", reviewers=("codex",), with_orchestrator=False)
        dr_pool = self.make_pool(dr_dir)
        for bad in ("fixing", "delegated", "failed"):
            with self.subTest(kind="design-review", phase=bad), self.assertRaises(RunnerError):
                dr_pool.phase(bad)
        self.assertEqual(dr_pool.phase("disputed"), {"phase": "disputed"})

        dl_dir = make_pool_run(self.root / "dl", self.repo, run_kind="delegate", reviewers=("codex",), with_orchestrator=False)
        dl_pool = self.make_pool(dl_dir)
        for bad in ("reviewing", "aggregating", "fixing", "disputed"):
            with self.subTest(kind="delegate", phase=bad), self.assertRaises(RunnerError):
                dl_pool.phase(bad)
        self.assertEqual(dl_pool.phase("delegated"), {"phase": "delegated"})

    def test_close_uses_closable_phases_and_preserves_failed_phase(self):
        # Closing a delegate run in "failed" phase works WITHOUT --force and keeps phase == "failed".
        dl_dir = make_pool_run(self.root / "dl1", self.repo, run_kind="delegate", reviewers=("codex",), with_orchestrator=False, phase="failed")
        st = RunStatus.load(dl_dir)
        st.add_agent("dltest-codex", role="worker", profile="codex", kind="codex", state="failed", tab="w1:t2", pane="w1:p2")
        self.herdr.tab_labels["w1:t2"] = "dl-dltest: codex ✗"

        out = self.make_pool(dl_dir).close(force=False)
        self.assertEqual(out["closed"], ["w1:t2"])
        self.assertEqual(out["failed"], {})
        disk = json.loads((dl_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(disk["phase"], "failed")
        self.assertNotIn("abort_reason", disk)

        # Even with force=True, closing a "failed" delegate run MUST NOT rewrite phase to "aborted".
        dl_dir2 = make_pool_run(self.root / "dl2", self.repo, run_kind="delegate", reviewers=("codex",), with_orchestrator=False, phase="failed")
        st2 = RunStatus.load(dl_dir2)
        st2.add_agent("dltest-codex", role="worker", profile="codex", kind="codex", state="failed", tab="w1:t3", pane="w1:p3")
        self.herdr.tab_labels["w1:t3"] = "dl-dltest: codex ✗"

        out2 = self.make_pool(dl_dir2).close(force=True)
        self.assertEqual(out2["closed"], ["w1:t3"])
        disk2 = json.loads((dl_dir2 / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(disk2["phase"], "failed")
        self.assertNotIn("abort_reason", disk2)

        # A delegate run still in "delegated" phase is refused without --force.
        dl_dir3 = make_pool_run(self.root / "dl3", self.repo, run_kind="delegate", reviewers=("codex",), with_orchestrator=False, phase="delegated")
        st3 = RunStatus.load(dl_dir3)
        st3.add_agent("dltest-codex", role="worker", profile="codex", kind="codex", state="working", tab="w1:t4", pane="w1:p4")
        self.herdr.tab_labels["w1:t4"] = "dl-dltest: codex"
        with self.assertRaises(RunnerError) as ctx:
            self.make_pool(dl_dir3).close(force=False)
        self.assertIn("still in phase delegated", str(ctx.exception))

    def test_live_agent_view_is_read_only_and_checks_session(self):
        # 1) When run.json recorded neither herdr_socket_path nor herdr_session -> None, zero herdr calls.
        no_sess_dir = make_pool_run(self.root / "nosess", self.repo, run_kind="delegate", reviewers=("codex",), with_orchestrator=False, phase="delegated")
        RunStatus.load(no_sess_dir).add_agent("dltest-codex", role="worker", profile="codex", kind="codex", state="working", tab="w1:t2", pane="w1:p2")
        self.herdr.agent_status["dltest-codex"] = ["done"]
        pool_no_sess = self.make_pool(no_sess_dir)
        self.assertIsNone(pool_no_sess.live_agent_view("dltest-codex", {"HERDR_SESSION": "ai", "HERDR_SOCKET_PATH": "/tmp/ai.sock"}))
        self.assertEqual(self.herdr.calls, [])

        # 2) When HERDR_SOCKET_PATH or HERDR_SESSION mismatches run.json -> None, zero herdr calls.
        sess_dir = make_pool_run(
            self.root / "sess", self.repo, run_kind="delegate", reviewers=("agy",),
            with_orchestrator=False, phase="delegated",
            herdr_session="ai", herdr_socket_path="/tmp/ai.sock",
        )
        st = RunStatus.load(sess_dir)
        st.add_agent("dltest-agy", role="worker", profile="agy", kind="agy", state="working", tab="w1:t2", pane="w1:p2")
        st.add_agent("dltest-grok", role="worker", profile="grok", kind="grok", state="working", tab="w1:t3", pane="w1:p3")
        st.add_agent(
            "dltest-claude", role="worker", profile="claude-opus", kind="claude", state="working",
            tab="w1:t4", pane="w1:p4", tab_label="dl: test-claude", terminal_id="term_claude",
        )
        self.herdr.tab_labels["w1:t4"] = "dl: test-claude"
        self.herdr.pane_terminals["w1:p4"] = "term_claude"
        self.herdr.pane_tabs["w1:p4"] = "w1:t4"
        status_before = (sess_dir / "status.json").read_bytes()

        pool = self.make_pool(sess_dir)
        for bad_env in (
            {},
            {"HERDR_SESSION": "work", "HERDR_SOCKET_PATH": "/tmp/work.sock"},
            {"HERDR_SESSION": "ai"},  # socket recorded, caller has none
            {"HERDR_SESSION": "work", "HERDR_SOCKET_PATH": "/tmp/ai.sock"},  # session disagrees with recorded session
        ):
            with self.subTest(bad_env=bad_env):
                self.assertIsNone(pool.live_agent_view("dltest-agy", bad_env))
        self.assertEqual(self.herdr.calls, [])

        # 3) Matching session: live views work, status.json is byte-for-byte identical, zero tab_rename / stop_holder.
        good_env = {"HERDR_SESSION": "ai", "HERDR_SOCKET_PATH": "/tmp/ai.sock"}
        live_wrappers = LiveWrappers(self)
        with mock.patch("herdr_review.exclusive.stop_holder") as stop_holder:
            # agy confirmation dialog overrides herdr's "done"
            self.herdr.agent_status["dltest-agy"] = ["done"]
            write_agy_state(sess_dir, "dltest-agy", agent_state="tool_use", confirm=True)
            self.assertEqual(
                pool.live_agent_view("dltest-agy", good_env),
                {"state": "blocked", "reason": "agy waits for a confirmation", "background": None},
            )

            # agy background tasks keep it working
            write_agy_state(sess_dir, "dltest-agy", tasks=2)
            self.assertEqual(
                pool.live_agent_view("dltest-agy", good_env),
                {"state": "working", "reason": None, "background": "agy: 2 background tasks"},
            )

            # agy idle with nothing pending returns herdr's live status
            write_agy_state(sess_dir, "dltest-agy")
            self.assertEqual(
                pool.live_agent_view("dltest-agy", good_env),
                {"state": "done", "reason": None, "background": None},
            )

            # grok background status line keeps it working
            self.herdr.agent_status["dltest-grok"] = ["done"]
            self.herdr.screens["dltest-grok"] = GROK_WAIT_SCREEN
            self.assertEqual(
                pool.live_agent_view("dltest-grok", good_env),
                {"state": "working", "reason": None, "background": "grok: 1 command still running"},
            )

            # live wrapper with secret is masked and keeps agent working
            live_wrappers.hold(register_wrapper(sess_dir, "dltest-claude", 4242, command="env TOKEN=s3cret pytest"))
            self.herdr.agent_status["dltest-claude"] = ["done"]
            self.assertEqual(
                pool.live_agent_view("dltest-claude", good_env),
                {"state": "working", "reason": None, "background": "running its command: env TOKEN=*** pytest"},
            )

            # agent_not_found -> checks pane once, then gone without writing status.json or stopping holder
            self.herdr.calls.clear()
            self.herdr.agent_status["dltest-claude"] = ["gone"]
            self.assertEqual(
                pool.live_agent_view("dltest-claude", good_env),
                {"state": "gone", "reason": "agent exited", "background": None},
            )
            self.assertEqual(
                self.herdr.calls_named("agent_get"),
                [("agent_get", "dltest-claude"), ("agent_get", "w1:p4")],
            )

            # another agent started in the same pane -> reports its state, skips old-name checks
            self.herdr.calls.clear()
            self.herdr.agent_status["w1:p4"] = ["working"]
            self.assertEqual(
                pool.live_agent_view("dltest-claude", good_env),
                {"state": "working", "reason": "another agent runs in its pane", "background": None},
            )
            self.assertEqual(
                self.herdr.calls_named("agent_get"),
                [("agent_get", "dltest-claude"), ("agent_get", "w1:p4")],
            )

            # pane hosts an idle agent: old-name live wrapper must be skipped (reports idle, not working)
            self.herdr.calls.clear()
            self.herdr.agent_status["w1:p4"] = ["idle"]
            self.assertEqual(
                pool.live_agent_view("dltest-claude", good_env),
                {"state": "idle", "reason": "another agent runs in its pane", "background": None},
            )

            # pane hosts an agent with unrecognized status -> unknown with pane reason
            self.herdr.agent_status["w1:p4"] = ["weird"]
            self.assertEqual(
                pool.live_agent_view("dltest-claude", good_env),
                {"state": "unknown", "reason": "another agent runs in its pane", "background": None},
            )
            self.herdr.agent_status.pop("w1:p4", None)

            # transient herdr error on pane fallback -> unknown
            self.herdr.calls.clear()
            orig_get = self.herdr.agent_get
            def fail_on_pane(target):
                if target == "w1:p4":
                    self.herdr.calls.append(("agent_get", target))
                    return HerdrResult(False, 124, error_code="timeout", message="pane probe timed out")
                return orig_get(target)
            self.herdr.agent_get = fail_on_pane
            self.assertEqual(
                pool.live_agent_view("dltest-claude", good_env),
                {"state": "unknown", "reason": "timeout: pane probe timed out", "background": None},
            )
            self.assertEqual(
                self.herdr.calls_named("agent_get"),
                [("agent_get", "dltest-claude"), ("agent_get", "w1:p4")],
            )
            self.herdr.agent_get = orig_get

            # transient herdr error -> unknown view, single call (no retries)
            self.herdr.calls.clear()
            self.herdr.agent_get = lambda name: (
                self.herdr.calls.append(("agent_get", name)) or HerdrResult(False, 124, error_code="timeout", message="timed out")
            )
            self.assertEqual(
                pool.live_agent_view("dltest-agy", good_env),
                {"state": "unknown", "reason": "timeout: timed out", "background": None},
            )
            self.assertEqual(self.herdr.calls_named("agent_get"), [("agent_get", "dltest-agy")])
            self.herdr.agent_get = orig_get

            stop_holder.assert_not_called()

        self.assertEqual(self.herdr.calls_named("tab_rename"), [])
        self.assertEqual(self.herdr.calls_named("pane_rename"), [])
        self.assertEqual((sess_dir / "status.json").read_bytes(), status_before)
        self.assertFalse((sess_dir / "runner.log").exists())

        # 4) Session-only match (no socket recorded), unknown agent name, and agy confirm beating live wrapper.
        sess_only_dir = make_pool_run(
            self.root / "sessonly", self.repo, run_kind="delegate", reviewers=("agy",),
            with_orchestrator=False, phase="delegated", herdr_session="ai",
        )
        st_only = RunStatus.load(sess_only_dir)
        st_only.add_agent("dltest-agy", role="worker", profile="agy", kind="agy", state="blocked-start", tab="w1:t2", pane="w1:p2")
        only_before = (sess_only_dir / "status.json").read_bytes()
        pool_only = self.make_pool(sess_only_dir)
        self.herdr.calls.clear()
        self.assertIsNone(pool_only.live_agent_view("dltest-agy", {"HERDR_SESSION": "work"}))
        self.assertIsNone(pool_only.live_agent_view("dltest-unknown", {"HERDR_SESSION": "ai"}))
        self.assertEqual(self.herdr.calls, [])
        live_wrappers.hold(register_wrapper(sess_only_dir, "dltest-agy", 5252, command="pytest"))
        write_agy_state(sess_only_dir, "dltest-agy", confirm=True)
        self.herdr.agent_status["dltest-agy"] = ["done"]
        self.assertEqual(
            pool_only.live_agent_view("dltest-agy", {"HERDR_SESSION": "ai"}),
            {"state": "blocked-start", "reason": "agy waits for a confirmation", "background": None},
        )
        self.assertEqual((sess_only_dir / "status.json").read_bytes(), only_before)

    def test_live_agent_view_checks_pane_ownership_before_pane_fallback(self):
        runs_root = self.root / "runs-live-own"
        run1 = make_pool_run(
            runs_root, self.repo,
            run_kind="delegate", run_id="dl0001", reviewers=("codex",), with_orchestrator=False, phase="finished",
            herdr_session="ai", herdr_socket_path="/tmp/ai.sock",
        )
        st1 = RunStatus.load(run1)
        st1.add_agent(
            "dl0001-codex", role="delegate", profile="codex", kind="codex", state="done",
            tab="w1:t4", pane="w1:p4", tab_label="dl: own-check", terminal_id="term_1",
        )
        status_before = (run1 / "status.json").read_bytes()

        run2 = make_pool_run(
            runs_root, self.repo,
            run_kind="delegate", run_id="dl0002", reviewers=("codex",), with_orchestrator=False, phase="delegated",
            herdr_session="ai", herdr_socket_path="/tmp/ai.sock",
        )
        RunStatus.load(run2).add_agent(
            "dl0002-codex", role="delegate", profile="codex", kind="codex", state="working",
            tab="w1:t4", pane="w1:p4", tab_label="dl: own-check", terminal_id="term_other_run",
        )

        pool = self.make_pool(run1)
        env = {"HERDR_SESSION": "ai", "HERDR_SOCKET_PATH": "/tmp/ai.sock"}
        self.herdr.agent_status["dl0001-codex"] = ["gone"]
        self.herdr.agent_status["w1:p4"] = ["working"]

        # 1) Tab closed while another agent now runs on a reused pane_id -> gone, no pane_get / agent_get(pane).
        self.herdr.calls.clear()
        self.assertEqual(
            pool.live_agent_view("dl0001-codex", env),
            {"state": "gone", "reason": "agent exited", "background": None},
        )
        self.assertEqual(self.herdr.calls_named("agent_get"), [("agent_get", "dl0001-codex")])
        self.assertEqual(self.herdr.calls_named("pane_get"), [])

        # 2) Tab renamed by user -> foreign, returns gone without probing agent_get(pane).
        self.herdr.calls.clear()
        self.herdr.tab_labels["w1:t4"] = "my-work"
        self.herdr.pane_terminals["w1:p4"] = "term_1"
        self.herdr.pane_tabs["w1:p4"] = "w1:t4"
        self.assertEqual(
            pool.live_agent_view("dl0001-codex", env),
            {"state": "gone", "reason": "agent exited", "background": None},
        )
        self.assertEqual(self.herdr.calls_named("agent_get"), [("agent_get", "dl0001-codex")])
        self.assertEqual(self.herdr.calls_named("pane_get"), [])

        # 3) Pane moved to another tab -> foreign, returns gone without probing agent_get(pane).
        self.herdr.calls.clear()
        self.herdr.tab_labels["w1:t4"] = "dl: own-check ✓"
        self.herdr.pane_tabs["w1:p4"] = "w1:t9"
        self.assertEqual(
            pool.live_agent_view("dl0001-codex", env),
            {"state": "gone", "reason": "agent exited", "background": None},
        )
        self.assertEqual(self.herdr.calls_named("agent_get"), [("agent_get", "dl0001-codex")])

        # 4) Pane holds terminal_id recorded by another run -> foreign, returns gone without probing agent_get(pane).
        self.herdr.calls.clear()
        self.herdr.pane_tabs["w1:p4"] = "w1:t4"
        self.herdr.pane_terminals["w1:p4"] = "term_other_run"
        self.assertEqual(
            pool.live_agent_view("dl0001-codex", env),
            {"state": "gone", "reason": "agent exited", "background": None},
        )
        self.assertEqual(self.herdr.calls_named("agent_get"), [("agent_get", "dl0001-codex")])

        # 5) Restored after herdr restart (unowned new terminal_id) -> still ours, probes agent_get(pane).
        self.herdr.calls.clear()
        self.herdr.pane_terminals["w1:p4"] = "term_after_restart"
        self.assertEqual(
            pool.live_agent_view("dl0001-codex", env),
            {"state": "working", "reason": "another agent runs in its pane", "background": None},
        )
        self.assertEqual(
            self.herdr.calls_named("agent_get"),
            [("agent_get", "dl0001-codex"), ("agent_get", "w1:p4")],
        )

        # 6) tab_get or pane_get error during ownership check -> unknown (fail-closed), no agent_get(pane).
        self.herdr.calls.clear()
        orig_tab_get = self.herdr.tab_get
        self.herdr.tab_get = lambda tab: HerdrResult(False, 124, error_code="timeout", message="tab timed out")
        try:
            self.assertEqual(
                pool.live_agent_view("dl0001-codex", env),
                {"state": "unknown", "reason": "timeout: tab timed out", "background": None},
            )
        finally:
            self.herdr.tab_get = orig_tab_get
        self.assertEqual(self.herdr.calls_named("agent_get"), [("agent_get", "dl0001-codex")])

        self.herdr.calls.clear()
        self.herdr.pane_get_errors["w1:p4"] = ("timeout", "pane timed out")
        try:
            self.assertEqual(
                pool.live_agent_view("dl0001-codex", env),
                {"state": "unknown", "reason": "timeout: pane timed out", "background": None},
            )
        finally:
            self.herdr.pane_get_errors.pop("w1:p4", None)
        self.assertEqual(self.herdr.calls_named("agent_get"), [("agent_get", "dl0001-codex")])

        # Strictly read-only across all cases: status.json untouched and runner.log never created.
        self.assertEqual((run1 / "status.json").read_bytes(), status_before)
        self.assertFalse((run1 / "runner.log").exists())

    def test_log_commits_handles_delegate_and_non_git_runs(self):
        # Non-git run without branch/head/merge_base returns None cleanly (no KeyError).
        plain_dir = self.root / "plain_commits"
        plain_dir.mkdir()
        dl_nongit = make_pool_run(self.root / "dl_nongit", plain_dir, run_kind="delegate", reviewers=("codex",), with_orchestrator=False)
        self.assertIsNone(self.make_pool(dl_nongit)._log_commits())

        # Git delegate run with head + branch (and NO merge_base) still computes commits cleanly.
        from herdr_review import gitutil
        dl_git = make_pool_run(self.root / "dl_git", self.repo, run_kind="delegate", reviewers=("codex",), with_orchestrator=False)
        run = json.loads((dl_git / "run.json").read_text(encoding="utf-8"))
        run["branch"] = gitutil.current_branch(self.repo)
        run["head"] = gitutil.head_commit(self.repo)
        (dl_git / "run.json").write_text(json.dumps(run), encoding="utf-8")
        self.assertEqual(self.make_pool(dl_git)._log_commits(), [])

        # Delegate run whose branch switched or was rewritten logs "recording no commits", not "--commits".
        run["branch"] = "other-branch"
        (dl_git / "run.json").write_text(json.dumps(run), encoding="utf-8")
        self.assertIsNone(self.make_pool(dl_git)._log_commits())
        log_text = (dl_git / "runner.log").read_text(encoding="utf-8")
        self.assertIn("recording no commits", log_text)
        self.assertNotIn("--commits", log_text)

        # Also check the rewritten-branch path for delegate.
        (dl_git / "runner.log").unlink()
        run["branch"] = gitutil.current_branch(self.repo)
        (dl_git / "run.json").write_text(json.dumps(run), encoding="utf-8")
        with mock.patch("herdr_review.pool.gitutil.is_ancestor", return_value=False):
            self.assertIsNone(self.make_pool(dl_git)._log_commits())
        log_text2 = (dl_git / "runner.log").read_text(encoding="utf-8")
        self.assertIn("recording no commits", log_text2)
        self.assertNotIn("--commits", log_text2)

    def test_read_only_pool_skips_config_error_logging_and_honors_environ(self):
        dl_dir = make_pool_run(self.root / "dl_ro", self.repo, run_kind="delegate", reviewers=("codex",), with_orchestrator=False)
        log_path = dl_dir / "runner.log"
        custom_env = {"HERDR_REVIEW_CONFIG": "/custom/config.yaml", "HERDR_REVIEW_LAUNCH_ENV_FOO": "bar"}
        with mock.patch("herdr_review.pool.load_config", side_effect=ConfigError(["broken config"])) as load_mock:
            pool = AgentPool(dl_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None, read_only=True, environ=custom_env)
        self.assertFalse(log_path.exists())
        self.assertEqual(pool.herdr.mask_values, [])
        passed_env = load_mock.call_args.kwargs["environ"]
        self.assertEqual(passed_env["HERDR_REVIEW_CONFIG"], "/custom/config.yaml")
        self.assertEqual(passed_env["FOO"], "bar")

    def test_runner_inherits_agent_pool_and_reexports_legacy_symbols(self):
        from herdr_review import pool as pool_mod
        from herdr_review import runner as runner_mod
        self.assertTrue(issubclass(runner_mod.Runner, AgentPool))
        for sym in (
            "RunnerError",
            "check_review_file",
            "retry_text",
            "template_filler_lines",
            "DRIFT_GONE",
            "DRIFT_NOTHING_NEW_OR_GONE",
            "BUSY_GRACE_SEC",
            "SCREEN_BUSY_LIMIT_SEC",
        ):
            with self.subTest(sym=sym):
                self.assertIs(getattr(runner_mod, sym), getattr(pool_mod, sym))

    def test_start_reviewers_pool_abort_on_place_error_and_non_git_skip_tree_hash(self):
        plain_dir = self.root / "plain"
        plain_dir.mkdir()
        dr_dir = make_pool_run(self.root / "dr_fail", plain_dir, run_kind="design-review", reviewers=("claude-opus", "codex"), with_orchestrator=False)
        orig = self.herdr.tab_create
        calls = {"n": 0}

        def flaky(workspace, cwd, label, env, focus=False):
            calls["n"] += 1
            if calls["n"] == 2:
                return HerdrResult(False, 1, error_code="server_error", message="boom")
            return orig(workspace, cwd, label, env, focus)

        self.herdr.tab_create = flaky
        pool = self.make_pool(dr_dir)
        with self.assertRaises(RunnerError) as ctx:
            pool.start_reviewers_pool(record_tree_hash=False, abort_on_place_error=True)
        self.assertIn(f"Run directory: {dr_dir}", str(ctx.exception))
        self.assertEqual(self.herdr.calls_named("tab_close"), [("tab_close", "w1:t2")])
        disk = json.loads((dr_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(disk["phase"], "aborted")
        self.assertIn("Run directory:", disk["abort_reason"])
        self.assertEqual(disk["agents"], {})
        self.assertIsNone(disk["tree_hash_before"])

    def test_agent_env_respects_interactive_opencode_flag(self):
        dr_dir = make_pool_run(self.root / "dr_oc", self.repo, run_kind="design-review", reviewers=("mimo",), with_orchestrator=False)
        dr_env = self.make_pool(dr_dir)._agent_env("drtest-mimo", "mimo", "opencode")
        self.assertEqual(dr_env["OPENCODE_CONFIG"], str(dr_dir / "opencode.json"))
        self.assertEqual(dr_env["OPENCODE_DISABLE_PROJECT_CONFIG"], "1")

        dl_dir = make_pool_run(self.root / "dl_oc", self.repo, run_kind="delegate", reviewers=("mimo",), with_orchestrator=False)
        dl_env = self.make_pool(dl_dir)._agent_env("dltest-mimo", "mimo", "opencode")
        self.assertEqual(dl_env["OPENCODE_CONFIG"], str(dl_dir / "opencode.json"))
        self.assertNotIn("OPENCODE_DISABLE_PROJECT_CONFIG", dl_env)

    def test_notify_relabel_orch_false_leaves_orchestrator_tab_alone(self):
        rv_dir = make_pool_run(self.root / "notify", self.repo, run_kind="review", reviewers=("codex",))
        self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
        out = self.make_pool(rv_dir).notify("question", body="choose", sound="request", relabel_orch=False)
        self.assertEqual(out, {"shown": True, "reason": "shown"})
        self.assertEqual(self.herdr.calls_named("tab_rename"), [])
        self.assertTrue(json.loads((rv_dir / "status.json").read_text(encoding="utf-8"))["waiting_for_user"])

    def test_send_agent_prompt_rechecks_sensor_before_screen_changed_materially(self):
        rv_dir = make_pool_run(self.root / "agy_recheck", self.repo, run_kind="review", reviewers=("agy",))
        self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        streaming = (
            "Antigravity CLI 1.6.0\n"
            "• Reading prompt\n"
            "• Scanning repository\n"
            "• Inspecting diff\n"
            "• Checking tests\n"
            "• Drafting findings\n"
        )
        write_agy_state(rv_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
        self.herdr.screens["hrtest-agy"] = tui
        self.herdr.prompt_errors["hrtest-agy"] = ("agent_prompt_stalled", "no activity")
        orig_read = self.herdr.agent_read
        reads = {"n": 0}

        def read_hook(agent, source="visible", lines=60):
            reads["n"] += 1
            # 1st read: mcp_check in _start_agent; 2nd read: before_screen; 3rd read: pre-retry mcp_check
            if reads["n"] == 3:
                write_agy_state(rv_dir, "hrtest-agy", agent_state="working", context_window=1000000, seq=2)
                self.herdr.screens["hrtest-agy"] = streaming
            return orig_read(agent, source=source, lines=lines)

        self.herdr.agent_read = read_hook
        clock = FakeClock()
        pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
        out = pool.start_reviewers_pool(record_tree_hash=False)
        self.assertEqual(out["agents"]["hrtest-agy"]["state"], "working")
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)

    def test_send_agent_prompt_handles_none_before_screen_safely_on_retry(self):
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"

        with self.subTest(case="transient_pre_prompt_read_failure"):
            self.herdr = FakeHerdr()
            self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
            rv_dir = make_pool_run(self.root / "agy_none_screen_transient", self.repo, run_kind="review", reviewers=("agy",))
            write_agy_state(rv_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
            # 1st: _start_agent mcp_check (tui); 2nd & 3rd: before_screen retry (None, tui); 4th: pre-retry mcp_check (tui)
            self.herdr.reads["hrtest-agy"] = [tui, None, tui, tui]
            orig_prompt = self.herdr.agent_prompt
            attempts = {"n": 0}

            def prompt_retry_works(agent, text, until=None, timeout_ms=None):
                attempts["n"] += 1
                if attempts["n"] == 2:
                    write_agy_state(rv_dir, "hrtest-agy", agent_state="working", context_window=1000000, seq=2)
                return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

            self.herdr.agent_prompt = prompt_retry_works
            clock = FakeClock()
            pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
            out = pool.start_reviewers_pool(record_tree_hash=False)
            self.assertEqual(out["agents"]["hrtest-agy"]["state"], "working")
            self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 2)
            self.assertEqual(len(self.herdr.calls_named("agent_read")), 4)

        with self.subTest(case="persistent_pre_prompt_read_failure"):
            self.herdr = FakeHerdr()
            self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
            rv_dir = make_pool_run(self.root / "agy_none_screen_persistent", self.repo, run_kind="review", reviewers=("agy",))
            write_agy_state(rv_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
            # 1st: _start_agent mcp_check (tui); 2nd & 3rd: before_screen both fail (None, None); 4th: pre-retry mcp_check (tui)
            self.herdr.reads["hrtest-agy"] = [tui, None, None, tui]
            clock = FakeClock()
            pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
            out = pool.start_reviewers_pool(record_tree_hash=False)
            self.assertEqual(out["agents"]["hrtest-agy"]["state"], "prompt_stalled")
            self.assertEqual(out["agents"]["hrtest-agy"]["reason"], "herdr reported working, but agy sensor stayed idle")
            self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)
            log_text = (rv_dir / "runner.log").read_text(encoding="utf-8")
            self.assertIn("hrtest-agy: pre-prompt screen was unavailable; not retrying", log_text)

    def test_send_agent_prompt_skips_retry_when_screen_changes_materially_while_idle(self):
        rv_dir = make_pool_run(self.root / "agy_changed_screen", self.repo, run_kind="review", reviewers=("agy",))
        self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
        before = "Step 1\n> Option A\nOption B\n"
        after = "Enter token:\ntoken...\n"
        write_agy_state(rv_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
        # 1st: _start_agent mcp_check; 2nd: before_screen; 3rd: pre-retry mcp_check
        self.herdr.reads["hrtest-agy"] = [before, before, after]
        clock = FakeClock()
        pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
        out = pool.start_reviewers_pool(record_tree_hash=False)
        self.assertEqual(out["agents"]["hrtest-agy"]["state"], "prompt_stalled")
        self.assertEqual(out["agents"]["hrtest-agy"]["reason"], "herdr reported working, but agy sensor stayed idle")
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)
        log_text = (rv_dir / "runner.log").read_text(encoding="utf-8")
        self.assertIn("hrtest-agy: screen changed unexpectedly after stalled prompt; not retrying", log_text)

    def test_send_agent_prompt_skips_retry_and_logs_when_screen_unreadable_after_stall(self):
        rv_dir = make_pool_run(self.root / "agy_unreadable_screen", self.repo, run_kind="review", reviewers=("agy",))
        self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        write_agy_state(rv_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
        # 1st: _start_agent mcp_check; 2nd: before_screen; 3rd & 4th: pre-retry mcp_check both fail
        self.herdr.reads["hrtest-agy"] = [tui, tui, None, None]
        clock = FakeClock()
        pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
        out = pool.start_reviewers_pool(record_tree_hash=False)
        self.assertEqual(out["agents"]["hrtest-agy"]["state"], "prompt_stalled")
        self.assertEqual(out["agents"]["hrtest-agy"]["reason"], "herdr reported working, but agy sensor stayed idle")
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)
        log_text = (rv_dir / "runner.log").read_text(encoding="utf-8")
        self.assertIn("hrtest-agy: screen could not be read after stalled prompt; not retrying", log_text)

    def test_send_agent_prompt_holds_when_confirm_appears_after_before_screen_read(self):
        rv_dir = make_pool_run(self.root / "agy_held_after_read", self.repo, run_kind="review", reviewers=("agy",))
        self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        write_agy_state(rv_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
        self.herdr.screens["hrtest-agy"] = tui
        orig_read = self.herdr.agent_read
        reads = {"n": 0}

        def read_opens_confirm(agent, source="visible", lines=60):
            reads["n"] += 1
            out = orig_read(agent, source=source, lines=lines)
            # 1st read: _start_agent mcp_check; 2nd read: before_screen in _send_agent_prompt
            if reads["n"] == 2:
                write_agy_state(rv_dir, "hrtest-agy", agent_state="tool_use", confirm=True, context_window=1000000, seq=2)
            return out

        self.herdr.agent_read = read_opens_confirm
        clock = AgyFakeClock()
        pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
        out = pool.start_reviewers_pool(record_tree_hash=False)
        a = out["agents"]["hrtest-agy"]
        self.assertEqual((a["state"], a["reason"]), ("blocked", "agy waits for a confirmation"))
        self.assertEqual(self.herdr.calls_named("agent_prompt"), [])
        disk = json.loads((rv_dir / "status.json").read_text(encoding="utf-8"))["agents"]["hrtest-agy"]
        self.assertFalse(disk["prompted"])
        log_text = (rv_dir / "runner.log").read_text(encoding="utf-8")
        self.assertIn("hrtest-agy: agy waits for a confirmation; nothing sent", log_text)

    def test_send_agent_prompt_retry_checks_fresh_sensor_against_original_before_state(self):
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        cases = (
            ("working", {"agent_state": "idle", "seq": 1}, {"agent_state": "working", "seq": 2}, "working", None),
            ("tasks_increased", {"agent_state": "idle", "tasks": 0, "seq": 1}, {"agent_state": "idle", "tasks": 1, "seq": 2}, "working", None),
            ("confirm", {"agent_state": "idle", "seq": 1}, {"agent_state": "tool_use", "confirm": True, "seq": 2}, "blocked", "agy waits for a confirmation"),
            ("error", {"agent_state": "idle", "seq": 1}, {"agent_state": "error", "seq": 2}, "failed", "agy entered error state after prompt"),
        )
        for label, before_st, retry_st, expected_state, expected_reason in cases:
            with self.subTest(case=label):
                self.herdr = FakeHerdr()
                self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
                rv_dir = make_pool_run(self.root / f"agy_retry_race_{label}", self.repo, run_kind="review", reviewers=("agy",))
                write_agy_state(rv_dir, "hrtest-agy", context_window=1000000, **before_st)
                self.herdr.screens["hrtest-agy"] = tui
                self.herdr.prompt_errors["hrtest-agy"] = ("agent_prompt_stalled", "no activity")
                clock = AgyFakeClock()
                pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
                orig_reload = pool._reload
                reloads = {"n": 0}

                def reload_triggers_late_transition():
                    reloads["n"] += 1
                    orig_reload()
                    # 1st reload is in _start_agent; 2nd reload is right before the in-place retry send.
                    if reloads["n"] == 2:
                        write_agy_state(rv_dir, "hrtest-agy", context_window=1000000, **retry_st)

                pool._reload = reload_triggers_late_transition
                out = pool.start_reviewers_pool(record_tree_hash=False)
                a = out["agents"]["hrtest-agy"]
                self.assertEqual((a["state"], a["reason"]), (expected_state, expected_reason))
                self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)

    def test_send_agent_prompt_skips_retry_when_sensor_file_disappears_before_retry(self):
        rv_dir = make_pool_run(self.root / "agy_missing_before_retry", self.repo, run_kind="review", reviewers=("agy",))
        self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        write_agy_state(rv_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
        self.herdr.screens["hrtest-agy"] = tui
        self.herdr.prompt_errors["hrtest-agy"] = ("agent_prompt_stalled", "no activity")
        orig_read = self.herdr.agent_read
        reads = {"n": 0}

        def read_deletes_state(agent, source="visible", lines=60):
            reads["n"] += 1
            if reads["n"] == 3:
                agy.state_path(rv_dir, "hrtest-agy").unlink(missing_ok=True)
            return orig_read(agent, source=source, lines=lines)

        self.herdr.agent_read = read_deletes_state
        clock = AgyFakeClock()
        pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
        out = pool.start_reviewers_pool(record_tree_hash=False)
        self.assertEqual(out["agents"]["hrtest-agy"]["state"], "prompt_stalled")
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)
        log_text = (rv_dir / "runner.log").read_text(encoding="utf-8")
        self.assertIn("agy state file disappeared before retry", log_text)

    def test_send_agent_prompt_retries_from_prior_error_and_respects_error_clearing(self):
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"

        with self.subTest(case="prior_error_retries_in_place"):
            self.herdr = FakeHerdr()
            self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
            rv_dir = make_pool_run(self.root / "agy_prior_err_retry", self.repo, run_kind="review", reviewers=("agy",))
            write_agy_state(rv_dir, "hrtest-agy", agent_state="error", context_window=1000000, seq=5)
            self.herdr.screens["hrtest-agy"] = tui
            orig_prompt = self.herdr.agent_prompt
            attempts = {"n": 0}

            def prompt_carried_error_then_working(agent, text, until=None, timeout_ms=None):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    write_agy_state(rv_dir, "hrtest-agy", agent_state="error", context_window=1000000, seq=6)
                else:
                    write_agy_state(rv_dir, "hrtest-agy", agent_state="working", context_window=1000000, seq=7)
                return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

            self.herdr.agent_prompt = prompt_carried_error_then_working
            clock = AgyFakeClock()
            pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
            out = pool.start_reviewers_pool(record_tree_hash=False)
            self.assertEqual(out["agents"]["hrtest-agy"]["state"], "working")
            self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 2)

        with self.subTest(case="error_cleared_then_fresh_error_fails_without_retry"):
            self.herdr = FakeHerdr()
            self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
            rv_dir = make_pool_run(self.root / "agy_prior_err_cleared", self.repo, run_kind="review", reviewers=("agy",))
            write_agy_state(rv_dir, "hrtest-agy", agent_state="error", context_window=1000000, seq=5)
            self.herdr.screens["hrtest-agy"] = tui
            orig_prompt = self.herdr.agent_prompt
            orig_read = self.herdr.agent_read
            reads = {"n": 0}

            def prompt_clears_to_idle(agent, text, until=None, timeout_ms=None):
                write_agy_state(rv_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=6)
                return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

            def read_writes_fresh_error(agent, source="visible", lines=60):
                reads["n"] += 1
                if reads["n"] == 3:
                    write_agy_state(rv_dir, "hrtest-agy", agent_state="error", context_window=1000000, seq=7)
                return orig_read(agent, source=source, lines=lines)

            self.herdr.agent_prompt = prompt_clears_to_idle
            self.herdr.agent_read = read_writes_fresh_error
            clock = AgyFakeClock()
            pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
            out = pool.start_reviewers_pool(record_tree_hash=False)
            a = out["agents"]["hrtest-agy"]
            self.assertEqual((a["state"], a["reason"]), ("failed", "agy entered error state after prompt"))
            self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)

        with self.subTest(case="sensor_appears_during_prompt_after_startup_fallback_retries"):
            self.herdr = FakeHerdr()
            self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
            rv_dir = make_pool_run(self.root / "agy_late_sensor_retry", self.repo, run_kind="review", reviewers=("agy",))
            self.herdr.screens["hrtest-agy"] = tui
            orig_prompt = self.herdr.agent_prompt
            attempts = {"n": 0}

            def prompt_creates_idle_then_working(agent, text, until=None, timeout_ms=None):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    write_agy_state(rv_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
                else:
                    write_agy_state(rv_dir, "hrtest-agy", agent_state="working", context_window=1000000, seq=2)
                return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

            self.herdr.agent_prompt = prompt_creates_idle_then_working
            clock = AgyFakeClock()
            pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
            out = pool.start_reviewers_pool(record_tree_hash=False)
            self.assertEqual(out["agents"]["hrtest-agy"]["state"], "working")
            self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 2)

    def test_send_agent_prompt_timeout_preserves_code_and_returncode_when_no_retry_and_retries_when_allowed(self):
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"

        with self.subTest(case="no_retry_preserves_timeout_and_124"):
            self.herdr = FakeHerdr()
            self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
            rv_dir = make_pool_run(self.root / "agy_timeout_preserve", self.repo, run_kind="review", reviewers=("agy",))
            st = RunStatus.load(rv_dir)
            st.add_agent("hrtest-agy", role="reviewer", profile="agy", kind="agy", state="idle", tab="w1:t2", pane="w1:p2")
            write_agy_state(rv_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
            self.herdr.agent_prompt = lambda *a, **k: HerdrResult(False, 124, error_code="timeout", message="herdr call timed out")
            clock = AgyFakeClock()
            pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
            res = pool._send_agent_prompt("hrtest-agy", "go", allow_agy_retry=False)
            self.assertEqual((res.ok, res.returncode, res.error_code, res.message), (False, 124, "timeout", "herdr call timed out"))
            self.assertEqual(clock.t, 0.0)

        with self.subTest(case="retry_allowed_retries_once_on_timeout"):
            self.herdr = FakeHerdr()
            self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
            rv_dir = make_pool_run(self.root / "agy_timeout_retry", self.repo, run_kind="review", reviewers=("agy",))
            write_agy_state(rv_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
            self.herdr.screens["hrtest-agy"] = tui
            orig_prompt = self.herdr.agent_prompt
            attempts = {"n": 0}

            def prompt_timeout_then_working(agent, text, until=None, timeout_ms=None):
                attempts["n"] += 1
                self.herdr.calls.append(("agent_prompt", agent, text, until, timeout_ms))
                if attempts["n"] == 1:
                    return HerdrResult(False, 124, error_code="timeout", message="herdr call timed out")
                write_agy_state(rv_dir, "hrtest-agy", agent_state="working", context_window=1000000, seq=2)
                return HerdrResult(True, 0, result={"ok": True})

            self.herdr.agent_prompt = prompt_timeout_then_working
            clock = AgyFakeClock()
            pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
            out = pool.start_reviewers_pool(record_tree_hash=False)
            self.assertEqual(out["agents"]["hrtest-agy"]["state"], "working")
            self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 2)

    def test_send_agent_prompt_pre_retry_confirm_error_and_confirm_fallback_outcomes(self):
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"

        with self.subTest(case="pre_retry_confirm"):
            self.herdr = FakeHerdr()
            self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
            rv_dir = make_pool_run(self.root / "agy_pr_confirm", self.repo, run_kind="review", reviewers=("agy",))
            write_agy_state(rv_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
            self.herdr.screens["hrtest-agy"] = tui
            self.herdr.prompt_errors["hrtest-agy"] = ("agent_prompt_stalled", "no activity")
            orig_read = self.herdr.agent_read
            reads = {"n": 0}

            def read_confirm(agent, source="visible", lines=60):
                reads["n"] += 1
                if reads["n"] == 3:
                    write_agy_state(rv_dir, "hrtest-agy", agent_state="tool_use", confirm=True, context_window=1000000, seq=2)
                return orig_read(agent, source=source, lines=lines)

            self.herdr.agent_read = read_confirm
            clock = AgyFakeClock()
            pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
            out = pool.start_reviewers_pool(record_tree_hash=False)
            a = out["agents"]["hrtest-agy"]
            self.assertEqual((a["state"], a["reason"]), ("blocked", "agy waits for a confirmation"))
            self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)
            disk = json.loads((rv_dir / "status.json").read_text(encoding="utf-8"))["agents"]["hrtest-agy"]
            self.assertTrue(disk["prompted"])
            self.assertTrue(disk["prompt_confirmed"])

        with self.subTest(case="pre_retry_error"):
            self.herdr = FakeHerdr()
            self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
            rv_dir = make_pool_run(self.root / "agy_pr_error", self.repo, run_kind="review", reviewers=("agy",))
            write_agy_state(rv_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
            self.herdr.screens["hrtest-agy"] = tui
            self.herdr.prompt_errors["hrtest-agy"] = ("agent_prompt_stalled", "no activity")
            orig_read = self.herdr.agent_read
            reads = {"n": 0}

            def read_error(agent, source="visible", lines=60):
                reads["n"] += 1
                if reads["n"] == 3:
                    write_agy_state(rv_dir, "hrtest-agy", agent_state="error", context_window=1000000, seq=2)
                return orig_read(agent, source=source, lines=lines)

            self.herdr.agent_read = read_error
            clock = AgyFakeClock()
            pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
            out = pool.start_reviewers_pool(record_tree_hash=False)
            a = out["agents"]["hrtest-agy"]
            self.assertEqual((a["state"], a["reason"]), ("failed", "agy entered error state after prompt"))
            self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)

        with self.subTest(case="confirm_prompt_fallback_when_file_disappears_on_herdr_ok"):
            self.herdr = FakeHerdr()
            self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
            rv_dir = make_pool_run(self.root / "agy_confirm_fallback", self.repo, run_kind="review", reviewers=("agy",))
            write_agy_state(rv_dir, "hrtest-agy", agent_state="idle", context_window=1000000, seq=1)
            self.herdr.screens["hrtest-agy"] = tui
            clock = AgyFakeClock(
                on_sleep=lambda t: agy.state_path(rv_dir, "hrtest-agy").unlink(missing_ok=True) if t == 1.0 else None
            )
            pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
            out = pool.start_reviewers_pool(record_tree_hash=False)
            self.assertEqual(out["agents"]["hrtest-agy"]["state"], "working")
            self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)
            log_text = (rv_dir / "runner.log").read_text(encoding="utf-8")
            self.assertIn(
                "hrtest-agy: agy state file disappeared during prompt confirmation; going by herdr's status alone",
                log_text,
            )

    def test_send_agent_prompt_stall_with_active_before_state_and_seq_tick_stays_stalled_without_retry(self):
        rv_dir = make_pool_run(self.root / "agy_active_seq_tick", self.repo, run_kind="review", reviewers=("agy",))
        self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
        st = RunStatus.load(rv_dir)
        st.add_agent("hrtest-agy", role="reviewer", profile="agy", kind="agy", state="idle", tab="w1:t2", pane="w1:p2")
        write_agy_state(rv_dir, "hrtest-agy", agent_state="working", context_window=1000000, seq=4, pending_input=0)
        self.herdr.prompt_errors["hrtest-agy"] = ("agent_prompt_stalled", "no activity")
        clock = AgyFakeClock(
            on_sleep=lambda t: write_agy_state(
                rv_dir, "hrtest-agy", agent_state="working", context_window=1000000, seq=5, pending_input=0
            ) if t == 0.5 else None
        )
        pool = self.make_pool(rv_dir, clock=clock, sleep=clock.sleep)
        out = pool.prompt("hrtest-agy")
        self.assertEqual((out["state"], out["reason"]), ("prompt_stalled", "no activity"))
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)
        self.assertEqual(clock.t, 10.0)

    def test_send_agent_prompt_accepts_fast_turn_and_preserves_followup_retry(self):
        from herdr_review import sensor

        rv_dir = make_pool_run(self.root / "agy_fast_turn", self.repo, run_kind="review", reviewers=("agy",))
        self.herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
        st = RunStatus.load(rv_dir)
        st.add_agent("hrtest-agy", role="reviewer", profile="agy", kind="agy", state="idle", tab="w1:t2", pane="w1:p2")
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        self.herdr.screens["hrtest-agy"] = tui
        state_file = agy.state_path(rv_dir, "hrtest-agy")
        idle_doc = {"agent_state": "idle", "confirm": False, "tasks": 0, "pending_input": 0,
                    "subagents": 0, "context_window": 1000000}
        sensor.write_state(state_file, idle_doc, seq=10)

        # Turn 1 completes before confirm_prompt runs (working -> idle).
        orig_prompt = self.herdr.agent_prompt

        def turn1_prompt(agent_name, text, **kw):
            sensor.write_state(state_file, {**idle_doc, "agent_state": "thinking"}, seq=11)
            sensor.write_state(state_file, idle_doc, seq=12)
            return orig_prompt(agent_name, text, **kw)

        self.herdr.agent_prompt = turn1_prompt
        clock1 = AgyFakeClock()
        pool1 = self.make_pool(rv_dir, clock=clock1, sleep=clock1.sleep)
        out1 = pool1.prompt("hrtest-agy")
        self.assertEqual(out1["state"], "working")
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)
        self.assertEqual(clock1.t, 0.0)

        # Turn 2: before_state still carries last_work_seq=11 from turn 1, yet if turn 2 is dropped
        # (herdr ok while sensor stays idle at seq=13), it must still stall and retry once.
        calls = 0

        def turn2_prompt(agent_name, text, **kw):
            nonlocal calls
            calls += 1
            if calls == 1:
                sensor.write_state(state_file, idle_doc, seq=13)
            else:
                sensor.write_state(state_file, {**idle_doc, "agent_state": "thinking"}, seq=14)
            return orig_prompt(agent_name, text, **kw)

        self.herdr.agent_prompt = turn2_prompt
        clock2 = AgyFakeClock()
        pool2 = self.make_pool(rv_dir, clock=clock2, sleep=clock2.sleep)
        out2 = pool2.prompt("hrtest-agy")
        self.assertEqual(out2["state"], "working")
        self.assertEqual(calls, 2)
        self.assertEqual(clock2.t, agy.PROMPT_CONFIRM_SEC)


if __name__ == "__main__":
    unittest.main()
