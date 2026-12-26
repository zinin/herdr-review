import fcntl
import json
import os
import secrets
import unittest
from pathlib import Path

from herdr_review import agy, exclusive
from herdr_review.runner import BUSY_GRACE_SEC, SCREEN_BUSY_LIMIT_SEC, Runner, RunnerError
from tests.unit.fakeherdr import FakeHerdr
from tests.unit.test_dialogs import GROK_WAIT_SCREEN
from tests.unit.test_runner_start import RunnerBase, make_run, write_agy_state


def register_wrapper(run_dir: Path, agent: str, pid: int, phase: str = "running", command: str = "go test ./...") -> Path:
    """An entry of the run's wrapper registry and its lock file, under a stem of their own, as `herdr-review exclusive`
    writes them. The lock file, which nobody holds yet: LiveWrappers.hold makes its wrapper live."""
    entry, lock = exclusive.wrapper_files(run_dir, f"{pid}-{secrets.token_hex(8)}")
    entry.parent.mkdir(exist_ok=True)
    lock.touch()
    entry.write_text(json.dumps({"pid": pid, "agent": agent, "run_id": "hrtest", "command": command, "phase": phase,
                                 "started_at": "2026-10-10T10:00:00+00:00", "running_since": None}))
    return lock


class LiveWrappers:
    """The wrappers that live in a test. Each holds the flock of its lock file through an fd the test keeps open, as a
    wrapper holds it while it lives; closing that fd ends it, as the kernel releases the lock of a wrapper that exits."""

    def __init__(self, test: unittest.TestCase):
        self.fds: list[int] = []
        test.addCleanup(self.end)

    def hold(self, lock: Path) -> None:
        fd = os.open(lock, os.O_RDWR | os.O_CLOEXEC)
        self.fds.append(fd)
        fcntl.flock(fd, fcntl.LOCK_EX)

    def end(self) -> None:
        """Every live wrapper ends."""
        while self.fds:
            os.close(self.fds.pop())


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class WaitTest(RunnerBase):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.run_dir = make_run(self.root, self.repo, reviewers=("claude-opus", "codex"))
        self.r = Runner(self.run_dir, herdr=self.herdr, poll_sec=5, clock=self.clock, sleep=self.clock.sleep)
        self.r.start_reviewers()

    def test_returns_on_state_change_and_reports_screen_change(self):
        self.herdr.agent_status["hrtest-claude-opus"] = ["working", "working", "done"]
        self.herdr.agent_status["hrtest-codex"] = ["working"]
        out = self.r.wait()
        self.assertEqual(out["reason"], "state_change")
        self.assertEqual(out["agents"]["hrtest-claude-opus"]["state"], "done")
        self.assertEqual(out["agents"]["hrtest-codex"]["state"], "working")
        self.assertEqual(out["pending"], ["hrtest-codex"])
        self.assertFalse(out["settled"])
        self.assertTrue(out["agents"]["hrtest-codex"]["screen_changed"])   # first wait: no baseline
        self.assertEqual(self.clock.t, 10)                                  # two sleeps of 5 s
        self.herdr.screens["hrtest-codex"] = "same"
        out = self.r.wait()
        self.assertEqual(out["reason"], "checkin")
        out = self.r.wait()
        self.assertFalse(out["agents"]["hrtest-codex"]["screen_changed"])
        self.herdr.screens["hrtest-codex"] = "different"
        out = self.r.wait()
        self.assertTrue(out["agents"]["hrtest-codex"]["screen_changed"])

    def test_checkin_after_interval(self):
        self.herdr.agent_status["hrtest-claude-opus"] = ["working"]
        self.herdr.agent_status["hrtest-codex"] = ["working"]
        out = self.r.wait()
        self.assertEqual(out["reason"], "checkin")
        self.assertGreaterEqual(self.clock.t, 300)
        self.assertEqual(sorted(out["pending"]), ["hrtest-claude-opus", "hrtest-codex"])
        self.assertGreaterEqual(out["agents"]["hrtest-codex"]["since_sec"], 0)

    def test_blocked_returns_immediately(self):
        self.herdr.agent_status["hrtest-claude-opus"] = ["working"]
        self.herdr.agent_status["hrtest-codex"] = ["working", "blocked"]
        out = self.r.wait()
        self.assertEqual(out["reason"], "state_change")
        self.assertEqual(out["agents"]["hrtest-codex"]["state"], "blocked")
        out = self.r.wait()                     # still blocked: return at once, do not spin to checkin
        self.assertEqual(out["reason"], "blocked")
        self.assertIn(("tab_rename", "w1:t3", "rv-hrtest: codex ❓"), self.herdr.calls)

    def test_blocked_start_stays_until_prompted(self):
        run_dir = make_run(self.root / "b", self.repo, reviewers=("codex",))
        herdr = FakeHerdr()
        herdr.start_errors["hrtest-codex"] = ("agent_not_ready", "startup dialog")
        r = Runner(run_dir, herdr=herdr, poll_sec=5, clock=self.clock, sleep=self.clock.sleep)
        r.start_reviewers()
        herdr.agent_status["hrtest-codex"] = ["blocked"]
        out = r.wait()
        self.assertEqual(out["reason"], "blocked")
        self.assertEqual(out["agents"]["hrtest-codex"]["state"], "blocked-start")
        herdr.agent_status["hrtest-codex"] = ["idle"]
        out = r.wait()
        self.assertEqual(out["agents"]["hrtest-codex"]["state"], "idle")
        self.assertFalse(r.status.agent("hrtest-codex")["prompted"])

    def test_gone_agent_is_terminal_with_last_screen(self):
        self.herdr.agent_status["hrtest-claude-opus"] = ["done"]
        self.herdr.agent_status["hrtest-codex"] = ["gone"]
        self.herdr.pane_screens["w1:p3"] = "Segmentation fault\nuser@host$ "
        out = self.r.wait()
        self.assertEqual(out["agents"]["hrtest-codex"]["state"], "gone")
        self.assertEqual(out["agents"]["hrtest-codex"]["reason"], "agent exited")
        self.assertIn("Segmentation", self.r.status.agent("hrtest-codex")["last_screen"])
        self.assertEqual(out["pending"], [])
        self.assertTrue(out["settled"])
        self.assertIn(("tab_rename", "w1:t3", "rv-hrtest: codex ✗"), self.herdr.calls)

    def test_settled_when_all_done(self):
        self.herdr.agent_status["hrtest-claude-opus"] = ["done"]
        self.herdr.agent_status["hrtest-codex"] = ["idle"]
        out = self.r.wait()
        self.assertIn(out["reason"], ("state_change", "settled"))
        self.assertTrue(out["settled"])
        out = self.r.wait()
        self.assertEqual(out["reason"], "settled")
        self.assertEqual(self.herdr.calls_named("agent_get")[-1][1], "hrtest-codex")

    def test_wait_single_agent(self):
        self.herdr.agent_status["hrtest-claude-opus"] = ["working"]
        self.herdr.agent_status["hrtest-codex"] = ["working", "done"]
        out = self.r.wait(agent="hrtest-codex")
        self.assertEqual(list(out["agents"]), ["hrtest-codex"])
        self.assertEqual(out["agents"]["hrtest-codex"]["state"], "done")
        with self.assertRaises(RunnerError):
            self.r.wait(agent="hrtest-nobody")

    def test_named_idle_wait_observes_live_herdr_state(self):
        self.r.status.set_agent_state("hrtest-codex", "idle")
        self.r.status.set_agent_state("hrtest-claude-opus", "done")
        self.herdr.agent_status["hrtest-codex"] = ["working"]
        self.herdr.agent_status["hrtest-claude-opus"] = ["done"]
        out = self.r.wait(agent="hrtest-codex")
        self.assertEqual(out["reason"], "state_change")
        self.assertEqual(out["agents"]["hrtest-codex"]["state"], "working")
        self.assertFalse(out["settled"])

    def test_unobservable_agent_keeps_its_state_and_the_run_continues(self):
        from herdr_review.herdr import HerdrResult
        orig = self.herdr.agent_get

        def get(name):
            if name == "hrtest-codex":
                self.herdr.calls.append(("agent_get", name))
                return HerdrResult(False, 1, error_code="server_error", message="socket closed")
            return orig(name)

        self.herdr.agent_get = get
        self.herdr.agent_status["hrtest-claude-opus"] = ["working"]
        out = self.r.wait()
        self.assertEqual(self.r.status.agent("hrtest-codex")["state"], "working")   # not taken out of the run
        self.assertIn("server_error", self.r.status.agent("hrtest-codex")["reason"])
        self.assertEqual(out["agents"]["hrtest-codex"]["state"], "working")
        self.assertIn("hrtest-codex", out["pending"])
        self.assertEqual(out["reason"], "checkin")
        self.assertNotEqual(out["agents"]["hrtest-claude-opus"]["state"], "failed")

    def test_agent_get_is_retried_before_the_observation_is_given_up(self):
        from herdr_review.herdr import HerdrResult
        orig = self.herdr.agent_get
        left = {"fails": 2}

        def get(name):
            if name == "hrtest-codex" and left["fails"]:
                left["fails"] -= 1
                self.herdr.calls.append(("agent_get", name))
                return HerdrResult(False, 1, error_code="timeout", message="herdr call timed out")
            return orig(name)

        self.herdr.agent_get = get
        self.herdr.agent_status["hrtest-claude-opus"] = ["working"]
        self.herdr.agent_status["hrtest-codex"] = ["done"]
        out = self.r.wait()
        self.assertEqual(out["agents"]["hrtest-codex"]["state"], "done")
        self.assertEqual(len([c for c in self.herdr.calls_named("agent_get") if c[1] == "hrtest-codex"]), 3)

    def test_wait_is_an_error_when_no_agent_can_be_observed(self):
        from herdr_review.herdr import HerdrResult

        def get(name):
            self.herdr.calls.append(("agent_get", name))
            return HerdrResult(False, 1, error_code="herdr_not_found", message="herdr not found in PATH")

        self.herdr.agent_get = get
        with self.assertRaises(RunnerError) as ctx:
            self.r.wait()
        self.assertIn("could not observe any agent", str(ctx.exception))
        self.assertIn("herdr_not_found", str(ctx.exception))
        self.assertEqual(self.r.status.agent("hrtest-codex")["state"], "working")

    def test_agent_not_found_is_gone_without_retrying(self):
        self.herdr.agent_status["hrtest-claude-opus"] = ["working"]
        self.herdr.agent_status["hrtest-codex"] = ["gone"]
        out = self.r.wait()
        self.assertEqual(out["agents"]["hrtest-codex"]["state"], "gone")
        self.assertEqual(len([c for c in self.herdr.calls_named("agent_get") if c[1] == "hrtest-codex"]), 1)

    def test_unexpected_agent_status_becomes_unknown(self):
        self.herdr.agent_status["hrtest-codex"] = ["launch_pending"]
        self.herdr.agent_status["hrtest-claude-opus"] = ["working"]
        out = self.r.wait()
        self.assertEqual(self.r.status.agent("hrtest-codex")["state"], "unknown")
        self.assertIn("launch_pending", self.r.status.agent("hrtest-codex")["reason"])
        self.assertNotEqual(out["agents"]["hrtest-claude-opus"]["state"], "failed")


class BackgroundWorkTest(RunnerBase):
    """herdr reports an agent idle or done while it waits for its own background work: its command in the build
    queue, or for grok a background task. The runner keeps it working and names the work in `background`."""

    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.run_dir = make_run(self.root, self.repo, reviewers=("claude-opus", "grok"), fixer="claude-opus")
        self.r = Runner(self.run_dir, herdr=self.herdr, poll_sec=5, clock=self.clock, sleep=self.clock.sleep,
                        wall_clock=lambda: 1000.0 + self.clock.t)
        self.r.start_reviewers()
        self.live = LiveWrappers(self)

    def busy(self, agent: str, pid: int = 4242, **entry) -> None:
        self.live.hold(register_wrapper(self.run_dir, agent, pid, **entry))

    def log(self) -> str:
        return (self.run_dir / "runner.log").read_text()

    def test_done_with_a_live_wrapper_stays_working(self):
        self.busy("hrtest-claude-opus")
        self.herdr.agent_status["hrtest-claude-opus"] = ["done"]
        self.herdr.agent_status["hrtest-grok"] = ["working"]
        out = self.r.wait()
        a = out["agents"]["hrtest-claude-opus"]
        self.assertEqual(out["reason"], "checkin")
        self.assertEqual((a["state"], a["background"]), ("working", "running its command: go test ./..."))
        self.assertIn("hrtest-claude-opus", out["pending"])
        self.assertEqual(self.log().count("hrtest-claude-opus: herdr reports done, kept working: running its command"), 1)

    def test_a_wrapper_waiting_for_its_turn_names_the_queue(self):
        self.busy("hrtest-claude-opus", phase="waiting", command="npm test")
        self.herdr.agent_status["hrtest-claude-opus"] = ["idle"]
        out = self.r.wait(agent="hrtest-claude-opus")
        self.assertEqual(out["agents"]["hrtest-claude-opus"]["background"], "waiting for its turn in the build queue: npm test")

    def test_the_running_wrapper_is_named_before_a_waiting_one(self):
        self.busy("hrtest-claude-opus", pid=4242, phase="waiting", command="npm test")
        self.busy("hrtest-claude-opus", pid=4343, phase="running", command="go test ./...")
        self.herdr.agent_status["hrtest-claude-opus"] = ["done"]
        out = self.r.wait(agent="hrtest-claude-opus")
        self.assertEqual(out["agents"]["hrtest-claude-opus"]["background"], "running its command: go test ./...")

    def test_another_agents_wrapper_or_a_dead_one_does_not_count(self):
        self.busy("hrtest-grok", pid=4242)
        register_wrapper(self.run_dir, "hrtest-claude-opus", 4343)       # its wrapper died: nobody holds its lock
        self.herdr.agent_status["hrtest-claude-opus"] = ["done"]
        out = self.r.wait(agent="hrtest-claude-opus")
        self.assertEqual((out["reason"], out["agents"]["hrtest-claude-opus"]["state"]), ("state_change", "done"))
        self.assertIsNone(out["agents"]["hrtest-claude-opus"]["background"])

    def test_the_grok_status_line_keeps_a_grok_agent_working(self):
        self.herdr.agent_status["hrtest-grok"] = ["done"]
        self.herdr.screens["hrtest-grok"] = GROK_WAIT_SCREEN
        out = self.r.wait(agent="hrtest-grok")
        self.assertEqual(out["reason"], "checkin")
        self.assertEqual(out["agents"]["hrtest-grok"]["state"], "working")
        self.assertEqual(out["agents"]["hrtest-grok"]["background"], "grok: 1 command still running")

    def test_the_grok_status_line_means_nothing_for_another_kind(self):
        self.herdr.agent_status["hrtest-claude-opus"] = ["idle"]
        self.herdr.screens["hrtest-claude-opus"] = GROK_WAIT_SCREEN
        out = self.r.wait(agent="hrtest-claude-opus")
        self.assertEqual(out["agents"]["hrtest-claude-opus"]["state"], "idle")

    def test_the_grace_holds_the_agent_for_30_s_after_its_work_ends(self):
        self.busy("hrtest-claude-opus")
        self.herdr.agent_status["hrtest-claude-opus"] = ["done"]
        self.assertEqual(self.r.wait(agent="hrtest-claude-opus")["reason"], "checkin")
        self.live.end()                                                # the command ended
        start = self.clock.t
        out = self.r.wait(agent="hrtest-claude-opus")
        self.assertEqual((out["reason"], out["agents"]["hrtest-claude-opus"]["state"]), ("state_change", "done"))
        self.assertEqual(self.clock.t - start, BUSY_GRACE_SEC)
        self.assertIn("hrtest-claude-opus: herdr reports done, kept working: its background work ended moments ago", self.log())
        self.assertIn("hrtest-claude-opus: its background work is over", self.log())

    def test_the_grace_holds_in_the_next_runner_process(self):
        self.busy("hrtest-claude-opus")
        self.herdr.agent_status["hrtest-claude-opus"] = ["done"]
        self.r.wait(agent="hrtest-claude-opus")                        # this `run wait` sees the wrapper
        self.live.end()                                                # the command ends
        later = Runner(self.run_dir, herdr=self.herdr, poll_sec=5, clock=self.clock, sleep=self.clock.sleep,
                       wall_clock=lambda: 1000.0 + self.clock.t)       # the next `run wait`, another process
        start = self.clock.t
        out = later.wait(agent="hrtest-claude-opus")
        self.assertEqual((out["reason"], out["agents"]["hrtest-claude-opus"]["state"]), ("state_change", "done"))
        self.assertEqual(self.clock.t - start, BUSY_GRACE_SEC)         # status.json carried when it was last busy

    def test_the_grok_line_alone_counts_for_30_minutes(self):
        self.herdr.agent_status["hrtest-grok"] = ["done"]
        self.herdr.screens["hrtest-grok"] = GROK_WAIT_SCREEN
        out = self.r.wait(agent="hrtest-grok")
        while out["reason"] == "checkin":
            out = self.r.wait(agent="hrtest-grok")
        self.assertEqual(out["agents"]["hrtest-grok"]["state"], "done")
        self.assertEqual(self.clock.t, SCREEN_BUSY_LIMIT_SEC + 5)                # the first poll past the limit
        self.assertEqual(self.log().count('hrtest-grok: grok has shown "1 command still running" for 30 minutes'), 1)
        self.assertNotIn("ended moments ago", self.log())              # nothing ended: no grace after the cutoff

    def test_the_screen_clock_starts_again_after_herdr_sees_the_agent_work(self):
        self.herdr.screens["hrtest-grok"] = GROK_WAIT_SCREEN
        self.herdr.agent_status["hrtest-grok"] = ["done"]
        self.r.wait(agent="hrtest-grok")                               # the line is seen: its 30-minute clock starts
        self.herdr.agent_status["hrtest-grok"] = ["working"]
        for _ in range(7):                                             # 35 minutes of work
            self.r.wait(agent="hrtest-grok")
        self.herdr.agent_status["hrtest-grok"] = ["done"]              # it waits for another background task
        out = self.r.wait(agent="hrtest-grok")
        self.assertEqual(out["agents"]["hrtest-grok"]["state"], "working")
        self.assertEqual(out["agents"]["hrtest-grok"]["background"], "grok: 1 command still running")
        self.assertNotIn("for 30 minutes", self.log())

    def test_blocked_wins_over_background_work(self):
        self.busy("hrtest-claude-opus")
        self.herdr.agent_status["hrtest-claude-opus"] = ["blocked"]
        out = self.r.wait(agent="hrtest-claude-opus")
        self.assertEqual(out["agents"]["hrtest-claude-opus"]["state"], "blocked")
        self.assertIsNone(out["agents"]["hrtest-claude-opus"]["background"])

    def test_unknown_with_a_live_wrapper_stays_working(self):
        self.busy("hrtest-claude-opus")
        self.herdr.agent_status["hrtest-claude-opus"] = ["unknown"]    # herdr cannot tell what the agent does
        out = self.r.wait(agent="hrtest-claude-opus")
        self.assertEqual(out["agents"]["hrtest-claude-opus"]["state"], "working")
        self.assertEqual(out["agents"]["hrtest-claude-opus"]["background"], "running its command: go test ./...")

    def test_background_is_cleared_once_herdr_sees_the_agent_work(self):
        self.busy("hrtest-claude-opus")
        self.herdr.agent_status["hrtest-claude-opus"] = ["done", "working"]
        out = self.r.wait(agent="hrtest-claude-opus")
        self.assertEqual(out["agents"]["hrtest-claude-opus"]["state"], "working")
        self.assertIsNone(out["agents"]["hrtest-claude-opus"]["background"])
        self.assertIn("hrtest-claude-opus: herdr reports working; its background work is no longer tracked", self.log())

    def test_the_fixer_stays_working_while_its_tests_run(self):
        self.r.start_fixer()
        self.r.status.agent("hrtest-fixer")["prompted"] = True         # it was given its task
        self.busy("hrtest-fixer")
        self.herdr.agent_status["hrtest-fixer"] = ["done"]
        out = self.r.wait(agent="hrtest-fixer")
        self.assertEqual(out["agents"]["hrtest-fixer"]["state"], "working")
        labels = [c[2] for c in self.herdr.calls_named("tab_rename") if c[2].startswith("rv-hrtest: fixer")]
        self.assertEqual(labels[-1], "rv-hrtest: fixer ⏳")
        self.assertNotIn("rv-hrtest: fixer ✓", labels)

    def test_a_secret_in_the_command_is_masked(self):   # Review Focus 2
        self.busy("hrtest-claude-opus", command="env TOKEN=s3cret go test ./...")
        self.herdr.agent_status["hrtest-claude-opus"] = ["done"]
        out = self.r.wait(agent="hrtest-claude-opus")
        self.assertEqual(out["agents"]["hrtest-claude-opus"]["background"], "running its command: env TOKEN=*** go test ./...")
        self.assertNotIn("s3cret", (self.run_dir / "status.json").read_text())
        self.assertNotIn("s3cret", self.log())

    def test_an_unreadable_grok_screen_goes_by_herdrs_status(self):   # Review Focus 3
        self.herdr.agent_status["hrtest-grok"] = ["done"]
        self.herdr.reads["hrtest-grok"] = [None]
        out = self.r.wait(agent="hrtest-grok")
        self.assertEqual((out["reason"], out["agents"]["hrtest-grok"]["state"]), ("state_change", "done"))

    def test_an_unreadable_grok_screen_neither_ends_nor_starts_a_stretch(self):
        self.herdr.agent_status["hrtest-grok"] = ["done"]
        self.herdr.screens["hrtest-grok"] = GROK_WAIT_SCREEN
        self.r.wait(agent="hrtest-grok")                               # the line is seen at 1000.0: a stretch starts
        self.herdr.reads["hrtest-grok"] = [None]
        self.r.wait(agent="hrtest-grok")                               # one read fails, then the line again
        self.assertEqual(self.r.status.agent("hrtest-grok")["screen_busy_since"], 1000.0)
        out = self.r.wait(agent="hrtest-grok")
        while out["reason"] == "checkin":                              # on past the 30-minute limit
            out = self.r.wait(agent="hrtest-grok")
        self.assertEqual(out["agents"]["hrtest-grok"]["state"], "done")
        self.herdr.reads["hrtest-grok"] = [None]
        self.r.wait(agent="hrtest-grok")                               # a read fails between two sightings
        self.r.wait(agent="hrtest-grok")                               # the line again
        self.clock.t += SCREEN_BUSY_LIMIT_SEC + 5
        out = self.r.wait(agent="hrtest-grok")                         # and 30 minutes later
        self.assertEqual(out["agents"]["hrtest-grok"]["state"], "done")
        self.assertEqual(self.r.status.agent("hrtest-grok")["screen_busy_since"], 1000.0)
        self.assertEqual(self.log().count('hrtest-grok: grok has shown "1 command still running" for 30 minutes'), 1)

    def test_a_live_wrapper_is_named_before_the_grok_line_and_stops_its_clock(self):   # Review Focus 5
        self.busy("hrtest-grok", command="go test -race ./...")
        self.herdr.agent_status["hrtest-grok"] = ["done"]
        self.herdr.screens["hrtest-grok"] = GROK_WAIT_SCREEN
        for _ in range(7):                                             # 35 minutes of check-ins
            out = self.r.wait(agent="hrtest-grok")
        self.assertEqual(out["agents"]["hrtest-grok"]["state"], "working")
        self.assertEqual(out["agents"]["hrtest-grok"]["background"], "running its command: go test -race ./...")
        self.assertIsNone(self.r.status.agent("hrtest-grok").get("screen_busy_since"))

    def test_the_summary_names_the_background_work(self):
        self.busy("hrtest-claude-opus")
        self.herdr.agent_status["hrtest-claude-opus"] = ["done"]
        self.r.wait(agent="hrtest-claude-opus")
        self.assertEqual(self.r._summary("hrtest-claude-opus")["background"], "running its command: go test ./...")

    def test_a_failed_agent_keeps_no_background_work(self):
        self.busy("hrtest-claude-opus")
        self.herdr.agent_status["hrtest-claude-opus"] = ["done"]
        self.r.wait(agent="hrtest-claude-opus")
        self.r.fail("hrtest-claude-opus", "the user took it off")
        a = self.r.status.agent("hrtest-claude-opus")
        self.assertEqual((a["state"], a["reason"], a.get("background")), ("failed", "the user took it off", None))
        self.assertIsNone(self.r._summary("hrtest-claude-opus")["background"])

    def test_an_exited_agent_keeps_no_background_work(self):
        self.busy("hrtest-grok")                                       # its wrapper outlives it
        self.herdr.agent_status["hrtest-grok"] = ["done"]
        self.r.wait(agent="hrtest-grok")
        self.herdr.agent_status["hrtest-grok"] = ["gone"]
        out = self.r.wait(agent="hrtest-grok")
        self.assertEqual((out["agents"]["hrtest-grok"]["state"], out["agents"]["hrtest-grok"]["background"]), ("gone", None))
        self.assertEqual(out["agents"]["hrtest-grok"]["reason"], "agent exited")

    def test_an_unexpected_herdr_status_leaves_no_background_work(self):
        self.busy("hrtest-claude-opus")
        self.herdr.agent_status["hrtest-claude-opus"] = ["done"]
        self.r.wait(agent="hrtest-claude-opus")                        # kept working: running its command
        self.herdr.agent_status["hrtest-claude-opus"] = ["launch_pending"]
        out = self.r.wait(agent="hrtest-claude-opus")
        a = out["agents"]["hrtest-claude-opus"]
        self.assertEqual((a["state"], a["background"]), ("unknown", None))

    def test_a_prompt_that_meets_a_dialog_leaves_no_background_work(self):
        self.busy("hrtest-claude-opus")
        self.herdr.agent_status["hrtest-claude-opus"] = ["done"]
        self.r.wait(agent="hrtest-claude-opus")
        self.herdr.prompt_errors["hrtest-claude-opus"] = ("agent_blocked", "a permission dialog is open")
        out = self.r.prompt("hrtest-claude-opus")
        self.assertEqual((out["state"], out["background"]), ("blocked", None))

    def test_background_work_of_an_agent_herdr_reports_blocked_is_no_longer_tracked(self):
        self.busy("hrtest-claude-opus")
        self.herdr.agent_status["hrtest-claude-opus"] = ["done"]
        self.r.wait(agent="hrtest-claude-opus")
        self.herdr.agent_status["hrtest-claude-opus"] = ["blocked"]    # its command may still run
        out = self.r.wait(agent="hrtest-claude-opus")
        a = out["agents"]["hrtest-claude-opus"]
        self.assertEqual((a["state"], a["background"]), ("blocked", None))
        self.assertIn("hrtest-claude-opus: herdr reports blocked; its background work is no longer tracked", self.log())
        self.assertNotIn("hrtest-claude-opus: its background work is over", self.log())


class AgyWaitTest(RunnerBase):
    """herdr misses agy's file dialog and reports its background waits idle or done: the sensor's state decides."""

    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.run_dir = make_run(self.root, self.repo, reviewers=("claude-opus", "agy"), fixer="claude-opus")
        self.n = "hrtest-agy"
        self.r = Runner(self.run_dir, herdr=self.herdr, poll_sec=5, clock=self.clock, sleep=self.clock.sleep,
                        wall_clock=lambda: 1000.0 + self.clock.t)
        write_agy_state(self.run_dir, self.n, agent_state="idle", context_window=1000000, seq=1)
        orig_prompt = self.herdr.agent_prompt

        def prompt_working(name, text, until=None, timeout_ms=None):
            if name == self.n:
                write_agy_state(self.run_dir, self.n, agent_state="working", context_window=1000000, seq=2)
            return orig_prompt(name, text, until=until, timeout_ms=timeout_ms)

        self.herdr.agent_prompt = prompt_working
        try:
            self.r.start_reviewers()
        finally:
            self.herdr.agent_prompt = orig_prompt

    def agent(self, out) -> dict:
        return out["agents"][self.n]

    def log(self) -> str:
        return (self.run_dir / "runner.log").read_text()

    def test_a_confirmation_blocks_whatever_herdr_reports(self):
        write_agy_state(self.run_dir, self.n, agent_state="tool_use", confirm=True)
        self.herdr.agent_status[self.n] = ["done"]
        out = self.r.wait(agent=self.n)
        a = self.agent(out)
        self.assertEqual((out["reason"], a["state"], a["reason"], a["background"]),
                         ("state_change", "blocked", "agy waits for a confirmation", None))
        self.assertEqual(self.r.wait(agent=self.n)["reason"], "blocked")
        self.assertEqual(self.herdr.tab_labels["w1:t3"], "rv-hrtest: agy ❓")

    def test_a_confirmation_blocks_under_idle_and_unknown_too(self):
        write_agy_state(self.run_dir, self.n, confirm=True)
        for live in ("idle", "unknown"):
            with self.subTest(live=live):
                self.r.status.set_agent_state(self.n, "working")
                self.herdr.agent_status[self.n] = [live]
                self.assertEqual(self.agent(self.r.wait(agent=self.n))["state"], "blocked")

    def test_an_answered_confirmation_lets_the_agent_go_on_and_leaves_no_reason(self):
        write_agy_state(self.run_dir, self.n, agent_state="tool_use", confirm=True)
        self.herdr.agent_status[self.n] = ["working"]          # herdr may even see a spinner above the dialog
        self.assertEqual(self.agent(self.r.wait(agent=self.n))["state"], "blocked")
        write_agy_state(self.run_dir, self.n, agent_state="working")
        a = self.agent(self.r.wait(agent=self.n))
        self.assertEqual((a["state"], a["reason"]), ("working", None))

    def test_agys_background_tasks_keep_it_working(self):
        write_agy_state(self.run_dir, self.n, tasks=2)
        self.herdr.agent_status[self.n] = ["done"]
        out = self.r.wait(agent=self.n)
        self.assertEqual((out["reason"], self.agent(out)["state"], self.agent(out)["background"]),
                         ("checkin", "working", "agy: 2 background tasks"))

    def test_a_turn_agy_has_not_finished_keeps_it_working(self):
        write_agy_state(self.run_dir, self.n, agent_state="tool_use")
        self.herdr.agent_status[self.n] = ["idle"]
        self.assertEqual(self.agent(self.r.wait(agent=self.n))["background"], "agy: tool_use")

    def test_an_idle_agy_without_tasks_goes_by_herdr(self):
        write_agy_state(self.run_dir, self.n)
        self.herdr.agent_status[self.n] = ["done"]
        out = self.r.wait(agent=self.n)
        self.assertEqual((out["reason"], self.agent(out)["state"], self.agent(out)["background"]),
                         ("state_change", "done", None))

    def test_an_agy_agent_in_error_goes_by_herdr(self):
        # a quota or API failure is no work: the failed agent must not hold the run as `working`
        write_agy_state(self.run_dir, self.n, agent_state="error")
        self.herdr.agent_status[self.n] = ["done"]
        out = self.r.wait(agent=self.n)
        self.assertEqual((out["reason"], self.agent(out)["state"], self.agent(out)["background"]),
                         ("state_change", "done", None))

    def test_without_a_state_file_herdr_judges_and_the_log_says_so_once(self):
        agy.state_path(self.run_dir, self.n).unlink(missing_ok=True)
        self.herdr.agent_status[self.n] = ["done"]
        self.assertEqual(self.agent(self.r.wait(agent=self.n))["state"], "done")
        self.r.wait(agent=self.n)
        self.assertEqual(self.log().count("hrtest-agy: no agy state file; going by herdr's status alone"), 1)

    def test_agys_signal_alone_counts_for_30_minutes(self):
        write_agy_state(self.run_dir, self.n, tasks=1)
        self.herdr.agent_status[self.n] = ["done"]
        out = self.r.wait(agent=self.n)
        while out["reason"] == "checkin":
            out = self.r.wait(agent=self.n)
        self.assertEqual(self.agent(out)["state"], "done")
        self.assertEqual(self.clock.t, SCREEN_BUSY_LIMIT_SEC + 5)
        self.assertEqual(self.log().count('hrtest-agy: agy has reported "agy: 1 background task" for 30 minutes'), 1)

    def test_the_grace_holds_after_agys_tasks_end(self):
        write_agy_state(self.run_dir, self.n, tasks=1)
        self.herdr.agent_status[self.n] = ["done"]
        self.assertEqual(self.r.wait(agent=self.n)["reason"], "checkin")
        write_agy_state(self.run_dir, self.n)
        start = self.clock.t
        out = self.r.wait(agent=self.n)
        self.assertEqual((out["reason"], self.agent(out)["state"]), ("state_change", "done"))
        self.assertEqual(self.clock.t - start, BUSY_GRACE_SEC)

    def test_a_confirmation_wins_over_a_live_wrapper(self):
        LiveWrappers(self).hold(register_wrapper(self.run_dir, self.n, 4242))
        write_agy_state(self.run_dir, self.n, confirm=True)
        self.herdr.agent_status[self.n] = ["done"]
        self.assertEqual(self.agent(self.r.wait(agent=self.n))["state"], "blocked")

    def test_a_blocked_start_agent_with_a_confirmation_stays_blocked_start(self):
        self.r.status.set_agent_state(self.n, "blocked-start")
        write_agy_state(self.run_dir, self.n, confirm=True)
        self.herdr.agent_status[self.n] = ["idle"]
        self.assertEqual(self.agent(self.r.wait(agent=self.n))["state"], "blocked-start")

    def test_a_confirmation_herdr_saw_first_is_named(self):
        write_agy_state(self.run_dir, self.n)                          # no confirmation yet
        self.herdr.agent_status[self.n] = ["blocked"]
        a = self.agent(self.r.wait(agent=self.n))
        self.assertEqual((a["state"], a["reason"]), ("blocked", None))
        write_agy_state(self.run_dir, self.n, confirm=True)            # then the sensor reports the dialog
        a = self.agent(self.r.wait(agent=self.n))
        self.assertEqual((a["state"], a["reason"]), ("blocked", "agy waits for a confirmation"))

    def test_an_unreadable_state_neither_ends_nor_starts_a_stretch(self):
        write_agy_state(self.run_dir, self.n, tasks=1)
        self.herdr.agent_status[self.n] = ["done"]
        self.r.wait(agent=self.n)                                      # the tasks are seen at 1000.0: a stretch starts
        unreadable = agy.state_path(self.run_dir, self.n)
        unreadable.write_text("{")                                     # a state that cannot be parsed
        out = self.r.wait(agent=self.n)
        self.assertEqual(self.agent(out)["state"], "done")             # no sign of work: herdr's status after the grace
        self.assertEqual(self.r.status.agent(self.n)["screen_busy_since"], 1000.0)
        write_agy_state(self.run_dir, self.n, tasks=1)                 # the tasks again: the same stretch goes on
        self.assertEqual(self.agent(self.r.wait(agent=self.n))["state"], "working")
        out = self.r.wait(agent=self.n)
        while out["reason"] == "checkin":                              # on past the 30-minute limit
            out = self.r.wait(agent=self.n)
        self.assertEqual(self.agent(out)["state"], "done")
        self.assertEqual(self.clock.t, SCREEN_BUSY_LIMIT_SEC + 5)      # the first poll past the limit from 1000.0
        unreadable.write_text("{")
        self.r.wait(agent=self.n)                                      # unreadable between two sightings
        write_agy_state(self.run_dir, self.n, tasks=1)
        self.r.wait(agent=self.n)                                      # the tasks again
        self.clock.t += SCREEN_BUSY_LIMIT_SEC + 5
        out = self.r.wait(agent=self.n)                                # and 30 minutes later
        self.assertEqual(self.agent(out)["state"], "done")
        self.assertEqual(self.r.status.agent(self.n)["screen_busy_since"], 1000.0)
        self.assertEqual(self.log().count('hrtest-agy: agy has reported "agy: 1 background task" for 30 minutes'), 1)

    def test_another_kind_ignores_an_agy_state_file(self):
        write_agy_state(self.run_dir, "hrtest-claude-opus", confirm=True)
        self.herdr.agent_status["hrtest-claude-opus"] = ["done"]
        out = self.r.wait(agent="hrtest-claude-opus")
        self.assertEqual(out["agents"]["hrtest-claude-opus"]["state"], "done")

if __name__ == "__main__":
    unittest.main()
