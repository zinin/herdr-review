import json
import unittest

from herdr_review.herdr import HerdrResult
from herdr_review.runner import RunnerError
from herdr_review.status import RunStatus
from tests.unit.test_runner_start import RunnerBase, make_run


class Killed(Exception):
    """herdr ended the calling process along with its tab."""


def killed():
    raise Killed()


class CloseTest(RunnerBase):
    def finished_run(self, layout="tabs"):
        run_dir = make_run(self.root, self.repo, layout=layout, reviewers=("codex", "gemini"))
        r = self.runner(run_dir)
        r.start_reviewers()
        r.start_fixer()
        r.finish([])
        self.herdr.calls.clear()
        return run_dir

    def test_close_shuts_every_tab_of_a_finished_run(self):
        run_dir = self.finished_run()
        out = self.runner(run_dir).close()
        self.assertEqual(out, {"closed": ["w1:t1", "w1:t2", "w1:t3", "w1:t4"], "already_closed": [], "left_open": [], "failed": {}})
        self.assertEqual([c[1] for c in self.herdr.calls_named("tab_close")], ["w1:t1", "w1:t2", "w1:t3", "w1:t4"])
        self.assertIn("closed_at", json.loads((run_dir / "status.json").read_text()))

    def test_grid_closes_the_orchestrator_tab_only(self):
        run_dir = self.finished_run(layout="grid")
        out = self.runner(run_dir).close()
        self.assertEqual(out["closed"], ["w1:t1"])
        self.assertEqual(self.herdr.calls_named("pane_close"), [])

    def test_a_run_in_progress_is_refused_unless_forced(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        r = self.runner(run_dir)
        r.start_reviewers()
        with self.assertRaises(RunnerError) as ctx:
            r.close()
        self.assertIn("still in phase reviewing", str(ctx.exception))
        self.assertIn("--force", str(ctx.exception))
        self.assertEqual(self.herdr.calls_named("tab_close"), [])
        self.assertEqual(r.close(force=True)["closed"], ["w1:t1", "w1:t2"])

    def test_a_forced_close_aborts_a_run_in_progress(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        (run_dir / "scratch" / "codex").mkdir(parents=True)
        r = self.runner(run_dir)
        r.start_reviewers()
        r.notify("x", sound="request")
        r.close(force=True)
        status = json.loads((run_dir / "status.json").read_text())
        self.assertEqual(status["phase"], "aborted")
        self.assertEqual(status["abort_reason"], "closed with --force")
        self.assertFalse(status["waiting_for_user"])
        self.assertIn("closed_at", status)
        self.assertFalse((run_dir / "scratch").exists())

    def test_a_forced_close_that_leaves_a_tab_open_keeps_the_run_in_progress(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        (run_dir / "scratch" / "codex").mkdir(parents=True)
        r = self.runner(run_dir)
        r.start_reviewers()
        self.herdr.close_errors["w1:t2"] = ("server_error", "boom")
        self.assertEqual(r.close(force=True)["failed"], {"w1:t2": "server_error: boom"})
        status = json.loads((run_dir / "status.json").read_text())
        self.assertEqual(status["phase"], "reviewing")
        self.assertIsNone(status.get("closed_at"))
        self.assertNotIn("abort_reason", status)
        self.assertTrue((run_dir / "scratch" / "codex").is_dir())
        self.assertIn("close --force: 1 of 2 did not close; the run stays in phase reviewing", (run_dir / "runner.log").read_text())
        del self.herdr.close_errors["w1:t2"]
        r.close(force=True)                                   # the retry closes the rest and ends the run
        final_status = json.loads((run_dir / "status.json").read_text())
        self.assertEqual(final_status["phase"], "aborted")
        self.assertTrue(final_status.get("closed_at"))
        self.assertFalse((run_dir / "scratch").exists())

    def test_a_forced_close_that_leaves_a_tab_open_retires_the_agents_whose_tabs_closed(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex", "gemini"))
        r = self.runner(run_dir)
        r.start_reviewers()
        self.herdr.close_errors["w1:t3"] = ("server_error", "boom")
        r.close(force=True)
        agents = json.loads((run_dir / "status.json").read_text())["agents"]
        # Its CLI went with its tab: a wrapper it left runs nothing more, though the run stays in progress.
        self.assertEqual((agents["hrtest-codex"]["state"], agents["hrtest-codex"]["reason"]),
                         ("gone", "its tab was closed by close --force"))
        self.assertEqual(agents["hrtest-gemini"]["state"], "working")         # its tab is still open
        self.assertIn("close --force: hrtest-codex is gone with its tab", (run_dir / "runner.log").read_text())

    def test_a_forced_close_from_the_orchestrators_tab_saves_before_that_tab_closes(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex", "gemini"))
        (run_dir / "scratch" / "codex").mkdir(parents=True)
        self.runner(run_dir).start_reviewers()
        self.herdr.on_close["w1:t1"] = killed                 # typed where HERDR_REVIEW_RUN names this run
        with self.assertRaises(Killed):
            self.runner(run_dir).close(force=True, environ={"HERDR_TAB_ID": "w1:t1"})
        self.assertEqual([c[1] for c in self.herdr.calls_named("tab_close")], ["w1:t2", "w1:t3", "w1:t1"])
        status = json.loads((run_dir / "status.json").read_text())
        self.assertEqual((status["phase"], status["abort_reason"]), ("aborted", "closed with --force"))
        self.assertIn("closed_at", status)
        self.assertFalse((run_dir / "scratch").exists())

    def test_the_callers_own_tab_failing_to_close_does_not_keep_the_run_in_progress(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        self.runner(run_dir).start_reviewers()
        self.herdr.close_errors["w1:t2"] = ("server_error", "boom")    # a shell in a reviewer's tab, no agent
        out = self.runner(run_dir).close(force=True, environ={"HERDR_TAB_ID": "w1:t2"})
        self.assertEqual(out["failed"], {"w1:t2": "server_error: boom"})
        self.assertEqual([c[1] for c in self.herdr.calls_named("tab_close")], ["w1:t1", "w1:t2"])
        status = json.loads((run_dir / "status.json").read_text())
        self.assertEqual(status["phase"], "aborted")
        self.assertIsNone(status.get("closed_at"))

    def test_a_fixer_the_orchestrator_starts_while_its_tab_closes_is_closed_too(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        self.runner(run_dir).start_reviewers()
        orchestrator = self.runner(run_dir)                  # its own process, still live
        self.herdr.on_close["w1:t1"] = orchestrator.start_fixer
        out = self.runner(run_dir).close(force=True)
        status = json.loads((run_dir / "status.json").read_text())
        self.assertEqual(out["closed"], ["w1:t1", "w1:t2", status["agents"]["hrtest-fixer"]["tab"]])
        self.assertEqual(status["phase"], "aborted")

    def test_a_fixer_started_while_a_reviewers_tab_closes_is_closed_too(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        self.runner(run_dir).start_reviewers()
        orchestrator = self.runner(run_dir)                  # its `run start-fixer` was already under way
        self.herdr.on_close["w1:t2"] = orchestrator.start_fixer
        out = self.runner(run_dir).close(force=True)
        status = json.loads((run_dir / "status.json").read_text())
        fixer = status["agents"]["hrtest-fixer"]["tab"]
        self.assertEqual(out, {"closed": ["w1:t1", "w1:t2", fixer], "already_closed": [], "left_open": [], "failed": {}})
        self.assertEqual(status["phase"], "aborted")

    def test_tabs_that_keep_opening_while_close_runs_keep_the_run_in_progress(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        self.runner(run_dir).start_reviewers()

        def one_more():                                      # every close opens another agent's tab
            tab = self.herdr.tab_create("w1", self.repo, "rv-hrtest: extra", {}).result["tab"]["tab_id"]
            RunStatus.load(run_dir).add_agent(f"hrtest-{tab}", role="reviewer", profile="codex", kind="codex", tab=tab, pane=None)
            self.herdr.on_close[tab] = one_more

        self.herdr.on_close["w1:t2"] = one_more
        out = self.runner(run_dir).close(force=True)
        self.assertEqual(out["closed"], ["w1:t1", "w1:t2", "w1:t3", "w1:t4"])       # three rounds after the orchestrator's
        self.assertEqual(out["failed"], {"w1:t5": "opened while close ran; not closed"})
        self.assertNotIn(("tab_close", "w1:t5"), self.herdr.calls)
        self.assertEqual(json.loads((run_dir / "status.json").read_text())["phase"], "reviewing")

    def test_a_run_the_orchestrator_finishes_while_its_tab_closes_stays_finished(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        self.runner(run_dir).start_reviewers()
        orchestrator = self.runner(run_dir)
        self.herdr.on_close["w1:t1"] = lambda: orchestrator.finish([])
        self.runner(run_dir).close(force=True)
        status = json.loads((run_dir / "status.json").read_text())
        self.assertEqual(status["phase"], "finished")
        self.assertNotIn("abort_reason", status)
        self.assertIn("closed_at", status)

    def test_a_forced_close_of_a_finished_run_keeps_it_finished(self):
        run_dir = self.finished_run()
        self.runner(run_dir).close(force=True)
        status = json.loads((run_dir / "status.json").read_text())
        self.assertEqual(status["phase"], "finished")
        self.assertNotIn("abort_reason", status)

    def test_a_tab_closed_by_hand_is_not_an_error(self):
        run_dir = self.finished_run()
        self.herdr.close_errors["w1:t3"] = ("tab_not_found", "tab w1:t3 not found")
        self.herdr.close_errors["w1:t4"] = ("server_error", "boom")
        out = self.runner(run_dir).close()
        self.assertEqual(out["closed"], ["w1:t1", "w1:t2"])
        self.assertEqual(out["already_closed"], ["w1:t3"])
        self.assertEqual(out["failed"], {"w1:t4": "server_error: boom"})
        self.assertIsNone(json.loads((run_dir / "status.json").read_text()).get("closed_at"))

    def test_close_records_closed_at_only_after_failed_tab_is_retried_and_closed(self):
        run_dir = self.finished_run()
        self.herdr.close_errors["w1:t4"] = ("server_error", "boom")
        first = self.runner(run_dir).close()
        self.assertEqual(first["failed"], {"w1:t4": "server_error: boom"})
        self.assertIsNone(json.loads((run_dir / "status.json").read_text()).get("closed_at"))
        del self.herdr.close_errors["w1:t4"]
        second = self.runner(run_dir).close()
        self.assertEqual(second["failed"], {})
        self.assertEqual(second["closed"], ["w1:t4"])
        self.assertTrue(json.loads((run_dir / "status.json").read_text()).get("closed_at"))

    def test_a_missing_herdr_binary_is_a_failure_not_a_closed_tab(self):
        run_dir = self.finished_run()
        self.herdr.close_errors["w1:t2"] = ("herdr_not_found", "herdr not found in PATH")
        out = self.runner(run_dir).close()
        self.assertEqual(out["already_closed"], [])
        self.assertEqual(out["failed"], {"w1:t2": "herdr_not_found: herdr not found in PATH"})

    def test_an_aborted_run_closes_the_orchestrator_tab_it_left_open(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        RunStatus.load(run_dir).set_phase("aborted")
        self.assertEqual(self.runner(run_dir).close()["closed"], ["w1:t1"])

    def launched_in(self, run_dir, session, socket):
        run = json.loads((run_dir / "run.json").read_text())
        run.update(herdr_session=session, herdr_socket_path=socket)
        (run_dir / "run.json").write_text(json.dumps(run))

    def test_a_caller_in_another_herdr_session_is_refused(self):
        ai = {"HERDR_SESSION": "ai", "HERDR_SOCKET_PATH": "/home/u/.config/herdr/sessions/ai/herdr.sock"}
        work = {"HERDR_SESSION": "work", "HERDR_SOCKET_PATH": "/home/u/.config/herdr/sessions/work/herdr.sock"}
        for i, (recorded, caller) in enumerate((
            (ai, work), (ai, {}),                                                        # {}: a shell outside herdr
            ({"HERDR_SESSION": "ai", "HERDR_SOCKET_PATH": None}, {"HERDR_SESSION": "work"}),
        )):
            with self.subTest(recorded=recorded, caller=caller):
                run_dir = make_run(self.root / str(i), self.repo, reviewers=("codex",))
                r = self.runner(run_dir)
                r.start_reviewers()
                self.launched_in(run_dir, recorded["HERDR_SESSION"], recorded["HERDR_SOCKET_PATH"])
                before = (run_dir / "status.json").read_text()
                with self.assertRaises(RunnerError) as ctx:
                    self.runner(run_dir).close(force=True, environ=caller)
                self.assertEqual(str(ctx.exception), "run hrtest was started in herdr session 'ai'; run close from a pane of that session")
                self.assertEqual(self.herdr.calls_named("tab_close"), [])
                self.assertEqual((run_dir / "status.json").read_text(), before)
        out = self.runner(run_dir).close(force=True, environ={"HERDR_SESSION": "ai"})   # the session of the launch
        self.assertEqual(out["closed"], ["w1:t1", "w1:t4"])

    def test_a_run_launched_before_the_session_was_recorded_still_closes(self):
        run_dir = self.finished_run()                                                  # run.json without the fields
        out = self.runner(run_dir).close(environ={"HERDR_SESSION": "work", "HERDR_SOCKET_PATH": "/tmp/work.sock"})
        self.assertEqual(out["closed"], ["w1:t1", "w1:t2", "w1:t3", "w1:t4"])

    def test_a_tab_id_that_now_names_someone_elses_tab_is_left_open(self):
        run_dir = self.finished_run()
        self.herdr.tab_labels["w1:t3"] = "build"                 # a restarted herdr gave the ID to another tab
        out = self.runner(run_dir).close()
        self.assertEqual(out, {"closed": ["w1:t1", "w1:t2", "w1:t4"], "already_closed": [], "left_open": ["w1:t3"], "failed": {}})
        self.assertNotIn(("tab_close", "w1:t3"), self.herdr.calls)
        self.assertIn("close: w1:t3 is now labelled 'build', not a tab of this run; left open", (run_dir / "runner.log").read_text())

    def test_a_forced_close_that_leaves_someone_elses_tab_open_still_aborts_the_run(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex", "gemini"))
        self.runner(run_dir).start_reviewers()
        self.herdr.tab_labels["w1:t3"] = "build"                 # no agent of this run is left behind it
        out = self.runner(run_dir).close(force=True)
        self.assertEqual(out, {"closed": ["w1:t1", "w1:t2"], "already_closed": [], "left_open": ["w1:t3"], "failed": {}})
        status = json.loads((run_dir / "status.json").read_text())
        self.assertEqual((status["phase"], status["abort_reason"]), ("aborted", "closed with --force"))

    def test_a_tab_herdr_cannot_describe_is_not_closed(self):
        run_dir = self.finished_run()
        self.herdr.tab_get = lambda tab: HerdrResult(False, 124, error_code="timeout", message="herdr call timed out")
        out = self.runner(run_dir).close()
        self.assertEqual(out["closed"], [])
        self.assertEqual(out["failed"]["w1:t2"], "timeout: herdr call timed out")
        self.assertEqual(self.herdr.calls_named("tab_close"), [])
        self.assertIn("close: cannot check w1:t2: timeout: herdr call timed out", (run_dir / "runner.log").read_text())


if __name__ == "__main__":
    unittest.main()
