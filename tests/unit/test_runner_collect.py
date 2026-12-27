import json
import stat
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from herdr_review import PACKAGE_ROOT, gitutil
from herdr_review.dialogs import AGY_LOGIN_REFUSAL, AGY_TRUST_REFUSAL
from herdr_review.herdr import HerdrResult
from herdr_review.runner import DRIFT_NOTHING_NEW_OR_GONE, Runner, retry_text
from tests.unit.fakeherdr import FakeHerdr
from tests.unit.test_agy import FakeClock
from tests.unit.test_dialogs import AGY_LOGIN_METHOD, AGY_TRUST_SCREEN
from tests.unit.test_runner_start import RunnerBase, git, make_run, write_agy_state
from tests.unit.test_runner_wait import LiveWrappers, register_wrapper

GOOD_REVIEW = "### Strengths\nx\n### Critical Issues\nNone.\n### Important Issues\nNone.\n### Minor Issues\nNone.\n### Assessment\n**Ready to merge:** Yes\n"


def short(repo: Path, rev: str = "HEAD") -> str:
    """<rev>'s abbreviated hash, as git abbreviates it."""
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "--short", rev], capture_output=True, text=True, check=True).stdout.strip()


class CollectTest(RunnerBase):
    def setUp(self):
        super().setUp()
        self.run_dir = make_run(self.root, self.repo, reviewers=("claude-opus", "codex"))
        self.r = Runner(self.run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None)
        self.r.start_reviewers()

    def settle(self, *names, state="done"):
        for n in names:
            self.r.status.set_agent_state(n, state)

    def test_valid_file_is_collected(self):
        (self.run_dir / "reviews" / "codex.md").write_text(GOOD_REVIEW)
        self.settle("hrtest-codex")
        out = self.r.collect()
        self.assertEqual(out["collected"], ["hrtest-codex"])
        self.assertEqual(out["pending"], ["hrtest-claude-opus"])
        self.assertEqual(out["failed"], {})
        self.assertFalse(out["drift"])
        self.assertTrue(self.r.status.agent("hrtest-codex")["result_ok"])
        self.assertIn(("tab_rename", "w1:t3", "rv-hrtest: codex ✓"), self.herdr.calls)

    def test_retry_text_matches_the_documented_invariant_literally(self):
        self.assertEqual(
            retry_text("/run/reviews/codex.md", "file missing", "/run/prompts/codex.md"),
            "You have not written a valid review to /run/reviews/codex.md (file missing)."
            " Read /run/prompts/codex.md and follow it exactly."
            " Write your complete review there now, in the required format, and reply DONE.",
        )
        self.assertEqual(
            retry_text("/run/reviews/codex.md", "file missing"),
            "You have not written a valid review to /run/reviews/codex.md (file missing)."
            " Write your complete review there now, in the required format, and reply DONE.",
        )

    def test_missing_file_is_retried_once_then_failed(self):
        self.settle("hrtest-codex", state="idle")
        out = self.r.collect()
        self.assertEqual(out["pending"], ["hrtest-claude-opus", "hrtest-codex"])
        last = self.herdr.calls_named("agent_prompt")[-1]
        self.assertEqual(last[1], "hrtest-codex")
        self.assertEqual(
            last[2],
            retry_text(str(self.run_dir / "reviews" / "codex.md"), "file missing", str(self.run_dir / "prompts" / "codex.md")),
        )
        a = self.r.status.agent("hrtest-codex")
        self.assertEqual((a["state"], a["collect_retries"], a["retries"]), ("working", 1, 0))
        self.settle("hrtest-codex", state="idle")
        self.herdr.pane_screens["w1:p3"] = "I could not write the file\n"
        out = self.r.collect()
        self.assertEqual(list(out["failed"]), ["hrtest-codex"])
        self.assertIn("file missing", out["failed"]["hrtest-codex"])
        self.assertIn("could not write", self.r.status.agent("hrtest-codex")["last_screen"])
        self.assertEqual(self.r.status.agent("hrtest-codex")["state"], "failed")

    def test_invalid_file_retry_mentions_missing_sections(self):
        (self.run_dir / "reviews" / "codex.md").write_text("### Strengths\nonly this\n")
        self.settle("hrtest-codex")
        self.r.collect()
        last = self.herdr.calls_named("agent_prompt")[-1]
        self.assertIn("missing sections: ### Critical Issues", last[2])

    def test_unprompted_idle_agent_gets_the_review_prompt_without_a_retry(self):
        a = self.r.status.agent("hrtest-codex")
        a["prompted"] = False
        self.settle("hrtest-codex", state="idle")
        out = self.r.collect()
        self.assertIn("hrtest-codex", out["pending"])
        last = self.herdr.calls_named("agent_prompt")[-1]
        self.assertEqual(last[2], f"Read {self.run_dir}/prompts/codex.md and follow it exactly.")
        self.assertEqual(self.r.status.agent("hrtest-codex")["retries"], 0)

    def test_a_manual_retry_does_not_spend_collects_own_re_prompt(self):
        self.r.prompt("hrtest-codex", retry=True)                    # the Phase 2 manual shake
        self.assertEqual(self.r.status.agent("hrtest-codex")["retries"], 1)
        self.assertEqual(self.r.status.agent("hrtest-codex")["collect_retries"], 0)
        self.settle("hrtest-codex", state="idle")
        out = self.r.collect()                                       # first miss: still re-prompted
        self.assertIn("hrtest-codex", out["pending"])
        self.assertEqual(out["failed"], {})
        self.assertIn("You have not written a valid review", self.herdr.calls_named("agent_prompt")[-1][2])
        a = self.r.status.agent("hrtest-codex")
        self.assertEqual((a["retries"], a["collect_retries"]), (1, 1))
        self.settle("hrtest-codex", state="idle")
        out = self.r.collect()                                       # second miss: failed
        self.assertIn("hrtest-codex", out["failed"])

    def test_a_prompt_stalled_reviewer_is_only_pending(self):
        self.settle("hrtest-codex", state="prompt_stalled")
        before = len(self.herdr.calls_named("agent_prompt"))
        out = self.r.collect()
        self.assertIn("hrtest-codex", out["pending"])
        self.assertEqual(out["failed"], {})
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), before)
        a = self.r.status.agent("hrtest-codex")
        self.assertEqual((a["retries"], a["collect_retries"]), (0, 0))

    def test_unknown_state_without_file_stays_pending(self):
        self.settle("hrtest-codex", state="unknown")
        self.herdr.agent_status["hrtest-codex"] = ["unknown"]          # collect looks again: herdr still cannot tell
        out = self.r.collect()
        self.assertIn("hrtest-codex", out["pending"])
        self.assertEqual([c for c in self.herdr.calls_named("agent_prompt") if c[1] == "hrtest-codex"][1:], [])
        (self.run_dir / "reviews" / "codex.md").write_text(GOOD_REVIEW)
        out = self.r.collect()
        self.assertIn("hrtest-codex", out["collected"])

    def test_failed_and_gone_are_reported(self):
        self.r.fail("hrtest-codex", "quota exceeded")
        self.r.status.set_agent_state("hrtest-claude-opus", "gone", reason="agent exited")
        out = self.r.collect()
        self.assertEqual(out["failed"], {"hrtest-codex": "quota exceeded", "hrtest-claude-opus": "agent exited"})

    def test_gone_with_valid_file_is_collected(self):
        (self.run_dir / "reviews" / "codex.md").write_text(GOOD_REVIEW)
        self.r.status.set_agent_state("hrtest-codex", "gone", reason="agent exited")
        out = self.r.collect()
        self.assertIn("hrtest-codex", out["collected"])
        self.assertNotIn("hrtest-codex", out["failed"])
        self.assertEqual(self.r.status.agent("hrtest-codex")["state"], "collected")

    def test_retry_prompt_error_does_not_keep_agent_pending(self):
        self.settle("hrtest-codex", state="idle")
        self.herdr.prompt_errors["hrtest-codex"] = ("agent_not_found", "gone")
        out = self.r.collect()
        self.assertNotIn("hrtest-codex", out["pending"])
        self.assertEqual(self.r.status.agent("hrtest-codex")["state"], "gone")
        self.assertIn("hrtest-codex", out["failed"])

    def test_drift_detected_only_while_reviewing(self):
        (self.repo / "a.txt").write_text("changed by a reviewer\n")
        out = self.r.collect()
        self.assertTrue(out["drift"])
        self.assertIn("a.txt", out["drift_status"])
        self.assertTrue(self.r.status.data["drift"])
        (self.repo / "a.txt").write_text("one\n")
        self.assertTrue(self.r.collect()["drift"])          # sticky
        run2 = make_run(self.root / "second", self.repo, reviewers=("codex",))
        r2 = Runner(run2, herdr=FakeHerdr(), poll_sec=0, sleep=lambda s: None)
        r2.start_reviewers()
        r2.phase("aggregating")
        (self.repo / "a.txt").write_text("changed by the fixer\n")
        self.assertFalse(r2.collect()["drift"])

    def reviewing_since_now(self, name: str) -> Runner:
        """A run whose run.json records the tree's `git status --short` lines as uncommitted, as launch does."""
        run_dir = make_run(self.root / name, self.repo, reviewers=("codex",))
        run = json.loads((run_dir / "run.json").read_text())
        run["uncommitted"] = gitutil.status_lines(self.repo)
        (run_dir / "run.json").write_text(json.dumps(run))
        r = Runner(run_dir, herdr=FakeHerdr(), poll_sec=0, sleep=lambda s: None)
        r.start_reviewers()
        return r

    def test_drift_status_lists_only_what_is_new_since_launch(self):
        (self.repo / "mine.txt").write_text("the owner's, untracked at launch\n")
        r = self.reviewing_since_now("own")
        (self.repo / "new.txt").write_text("written during the review\n")
        out = r.collect()
        self.assertTrue(out["drift"])
        self.assertEqual(out["drift_status"], "?? new.txt\n")

    def test_drift_status_says_so_when_nothing_is_new_or_gone_since_launch(self):
        (self.repo / "a.txt").write_text("the owner's edit\n")
        r = self.reviewing_since_now("again")
        (self.repo / "a.txt").write_text("the owner's edit, edited again\n")
        out = r.collect()
        self.assertTrue(out["drift"])
        self.assertEqual(out["drift_status"], DRIFT_NOTHING_NEW_OR_GONE + "\n")
        self.assertIn("an edit or a revert", out["drift_status"])        # a revert is not ruled out

    def test_drift_status_names_a_file_inside_an_untracked_directory_of_the_launch(self):
        (self.repo / "notes").mkdir()
        (self.repo / "notes" / "one.md").write_text("the owner's notes\n")
        r = self.reviewing_since_now("untracked-dir")                    # `?? notes/`
        (self.repo / "notes" / "new.md").write_text("written during the review\n")   # still only `?? notes/`
        out = r.collect()
        self.assertTrue(out["drift"])
        self.assertEqual(out["drift_status"], DRIFT_NOTHING_NEW_OR_GONE + "\n")
        self.assertIn("a file appeared, changed or was deleted inside an untracked directory that was already there at"
                      " launch", out["drift_status"])
        self.assertNotIn("went inside", out["drift_status"])               # it read as "entered"

    def test_drift_status_names_uncommitted_work_gone_since_launch(self):
        (self.repo / "a.txt").write_text("the owner's edit\n")
        r = self.reviewing_since_now("gone")
        git(self.repo, "checkout", "--", "a.txt")                        # the owner's edit wiped during the review
        out = r.collect()
        self.assertTrue(out["drift"])
        self.assertEqual(out["drift_status"], "gone since launch:  M a.txt\n")

    def test_an_edit_staged_since_launch_is_not_gone(self):
        (self.repo / "a.txt").write_text("the owner's edit\n")
        r = self.reviewing_since_now("staged")                           # ` M a.txt`
        git(self.repo, "add", "a.txt")                                   # the same edit, only staged
        out = r.collect()
        self.assertTrue(out["drift"])
        self.assertEqual(out["drift_status"], "M  a.txt\n")

    def test_an_untracked_file_added_since_launch_is_not_gone(self):
        (self.repo / "n.txt").write_text("the owner's new file\n")
        r = self.reviewing_since_now("added")                            # `?? n.txt`
        git(self.repo, "add", "n.txt")
        out = r.collect()
        self.assertTrue(out["drift"])
        self.assertEqual(out["drift_status"], "A  n.txt\n")

    def test_an_untracked_directory_stays_while_a_path_under_it_is_listed(self):
        (self.repo / "dir").mkdir()
        (self.repo / "dir" / "f.txt").write_text("f\n")
        (self.repo / "dir" / "g.txt").write_text("g\n")
        r = self.reviewing_since_now("dir")                              # `?? dir/`
        git(self.repo, "add", "dir/f.txt")                               # `A  dir/f.txt` and `?? dir/g.txt` now
        out = r.collect()
        self.assertEqual(out["drift_status"], "A  dir/f.txt\n?? dir/g.txt\n")

    def test_both_paths_of_a_rename_count_and_quoted_paths_match(self):
        (self.repo / "a.txt").write_text("the owner's edit\n")
        (self.repo / "my dir").mkdir()
        (self.repo / "my dir" / "f g.txt").write_text("f\n")
        r = self.reviewing_since_now("quoted")                           # ` M a.txt`, `?? "my dir/"`
        git(self.repo, "mv", "a.txt", "b c.txt")                         # a.txt is the rename's old path now
        git(self.repo, "add", "my dir/f g.txt")                          # git quotes a path with a space
        out = r.collect()
        self.assertEqual(out["drift_status"], 'RM a.txt -> "b c.txt"\nA  "my dir/f g.txt"\n')

    def test_a_rename_of_the_launch_counts_by_its_new_path(self):
        git(self.repo, "mv", "a.txt", "b.txt")
        r = self.reviewing_since_now("renamed")                          # `R  a.txt -> b.txt`
        git(self.repo, "checkout", "HEAD", "--", "a.txt")                # a.txt is back, b.txt still holds the work
        out = r.collect()
        self.assertEqual(out["drift_status"], "A  b.txt\n")

    def test_a_file_that_shows_only_as_its_untracked_directory_now_is_not_gone(self):
        (self.repo / "newdir").mkdir()
        (self.repo / "newdir" / "x.py").write_text("the owner's new module\n")
        git(self.repo, "add", "newdir/x.py")
        r = self.reviewing_since_now("unstaged")                         # `A  newdir/x.py`
        git(self.repo, "rm", "-q", "--cached", "newdir/x.py")            # unstaged: git lists only `?? newdir/`
        out = r.collect()
        self.assertEqual(out["drift_status"], "?? newdir/\n")

    def test_an_untracked_directory_inside_one_that_shows_whole_now_is_not_gone(self):
        (self.repo / "a").mkdir()
        (self.repo / "a" / "t.txt").write_text("tracked\n")
        git(self.repo, "add", "a/t.txt")
        git(self.repo, "commit", "-q", "-m", "a")
        (self.repo / "a" / "b").mkdir()
        (self.repo / "a" / "b" / "n.txt").write_text("the owner's\n")
        r = self.reviewing_since_now("nested")                           # `?? a/b/`
        git(self.repo, "rm", "-q", "--cached", "a/t.txt")                # a/ holds no tracked file now: `?? a/`
        out = r.collect()
        self.assertEqual(out["drift_status"], "D  a/t.txt\n?? a/\n")


class FinishTest(RunnerBase):
    def test_finish_tabs_without_closing(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        r = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None)
        r.start_reviewers()
        (run_dir / "reviews" / "codex.md").write_text(GOOD_REVIEW)
        r.status.set_agent_state("hrtest-codex", "done")
        r.collect()
        r.start_fixer()
        r.notify("x", sound="request")
        out = r.finish(["abc123", ""])
        self.assertEqual(out, {"phase": "finished", "commits": ["abc123"], "closed": []})
        self.assertEqual(r.status.data["phase"], "finished")
        self.assertIsNotNone(r.status.data["finished_at"])
        self.assertFalse(r.status.data["waiting_for_user"])
        self.assertIn(("tab_rename", "w1:t1", "rv-hrtest: orch ✓"), self.herdr.calls)
        note = self.herdr.calls_named("notification_show")[-1]
        self.assertEqual(note[1], "herdr-review: готово")
        self.assertIn("отзывов 1", note[2])
        self.assertIn("коммитов 1", note[2])
        self.assertEqual(note[3], "done")
        self.assertEqual(self.herdr.calls_named("tab_close"), [])

    def reviewed_run(self, commits: int = 2, launched_now: bool = False) -> Path:
        """A run whose merge_base is real, with <commits> commits on top of it, launched on the branch the repository
        is on; <launched_now>: its run.json records the HEAD of now as the HEAD at launch."""
        base = gitutil.merge_base(self.repo, "HEAD")
        for i in range(commits):
            (self.repo / "a.txt").write_text(f"change {i}\n")
            git(self.repo, "commit", "-q", "-am", f"change {i}")
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        run = json.loads((run_dir / "run.json").read_text())
        run["merge_base"] = base
        run["branch"] = gitutil.current_branch(self.repo)          # as launch records it; make_run's is `feat`
        if launched_now:
            run["head"] = gitutil.head_commit(self.repo)
        (run_dir / "run.json").write_text(json.dumps(run))
        return run_dir

    def test_finish_records_the_commits_git_reports(self):
        run_dir = self.reviewed_run(2)
        r = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None)
        out = r.finish([])                                   # --commits omitted entirely
        self.assertEqual(out["commits"], [short(self.repo, "HEAD"), short(self.repo, "HEAD~1")])
        self.assertEqual(r.status.data["commits"], out["commits"])
        note = self.herdr.calls_named("notification_show")[-1]
        self.assertIn("коммитов 2", note[2])

    def test_finish_prefers_git_over_the_orchestrator_and_logs_the_difference(self):
        run_dir = self.reviewed_run(1)
        r = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None)
        out = r.finish(["deadbee", "cafe123"])
        self.assertEqual(len(out["commits"]), 1)
        self.assertNotIn("deadbee", out["commits"])
        log = (run_dir / "runner.log").read_text()
        self.assertIn("deadbee", log)
        self.assertIn("does not match", log)

    def test_finish_falls_back_to_the_passed_commits_when_git_fails(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))   # merge_base is 0000…
        run = json.loads((run_dir / "run.json").read_text())
        run["branch"] = gitutil.current_branch(self.repo)                 # still on the branch of the launch
        (run_dir / "run.json").write_text(json.dumps(run))
        r = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None)
        out = r.finish(["abc123", ""])
        self.assertEqual(out["commits"], ["abc123"])
        self.assertIn("cannot read the commit list", (run_dir / "runner.log").read_text())

    def test_finish_falls_back_to_the_passed_commits_when_git_cannot_name_the_branch(self):
        run_dir = self.reviewed_run(0, launched_now=True)
        git(self.repo, "switch", "-q", "--orphan", "other")     # a branch with no commit: rev-parse cannot name HEAD
        out = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None).finish(["abc123"])
        self.assertEqual(out["commits"], ["abc123"])
        log = (run_dir / "runner.log").read_text()
        self.assertIn("finish: cannot read the commit list from git: git rev-parse --abbrev-ref HEAD failed", log)
        self.assertNotIn("switched during the run", log)

    def test_finish_closes_agents_when_configured(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",), close=True)
        r = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None)
        r.start_reviewers()
        r.start_fixer()
        out = r.finish([])
        self.assertEqual(sorted(out["closed"]), ["w1:t2", "w1:t3"])
        self.assertEqual(sorted(c[1] for c in self.herdr.calls_named("tab_close")), ["w1:t2", "w1:t3"])

    def test_finish_grid_closes_panes(self):
        run_dir = make_run(self.root, self.repo, layout="grid", reviewers=("codex",), close=True)
        r = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None)
        r.start_reviewers()
        r.start_fixer()
        out = r.finish([])
        self.assertEqual(sorted(out["closed"]), ["w1:p2", "w1:p3"])
        self.assertEqual(self.herdr.calls_named("tab_close"), [])

    def test_finish_leaves_open_a_tab_id_that_now_names_someone_elses_tab(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",), close=True)
        r = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None)
        r.start_reviewers()
        r.start_fixer()
        self.herdr.tab_labels["w1:t2"] = "build"
        out = r.finish([])
        self.assertEqual(out["closed"], ["w1:t3"])
        self.assertNotIn(("tab_close", "w1:t2"), self.herdr.calls)

    def test_finish_does_not_report_failed_close_as_closed(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",), close=True)
        r = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None)
        r.start_reviewers()
        r.start_fixer()
        self.herdr.close_errors["w1:t2"] = ("server_error", "boom")
        out = r.finish([])
        self.assertEqual(out["closed"], ["w1:t3"])
        self.assertNotIn("w1:t2", out["closed"])
        self.assertIn("finish: close w1:t2 failed: server_error: boom", (run_dir / "runner.log").read_text())

    def test_finish_counts_only_the_commits_made_during_the_run(self):
        run_dir = self.reviewed_run(2)                      # two branch commits made before the launch
        run = json.loads((run_dir / "run.json").read_text())
        run["head"] = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        (run_dir / "run.json").write_text(json.dumps(run))
        (self.repo / "a.txt").write_text("fixed during the run\n")
        git(self.repo, "commit", "-q", "-am", "fix during the run")
        out = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None).finish([])
        self.assertEqual(out["commits"], [short(self.repo)])
        self.assertIn("коммитов 1", self.herdr.calls_named("notification_show")[-1][2])

    def test_a_branch_rebased_during_the_run_records_the_orchestrators_commits(self):
        git(self.repo, "switch", "-q", "-c", "feat")
        run_dir = self.reviewed_run(2, launched_now=True)       # two branch commits, then the launch
        git(self.repo, "switch", "-q", "master")
        (self.repo / "b.txt").write_text("master moves on\n")
        git(self.repo, "add", "b.txt")
        git(self.repo, "commit", "-q", "-m", "master moves on")
        git(self.repo, "switch", "-q", "feat")
        git(self.repo, "rebase", "-q", "master")                # the owner rebases during the run
        (self.repo / "a.txt").write_text("fixed during the run\n")
        git(self.repo, "commit", "-q", "-am", "fix during the run")
        fix = short(self.repo)
        out = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None).finish([fix])
        self.assertEqual(out["commits"], [fix])                 # not the rebased commits and master's
        self.assertIn("коммитов 1", self.herdr.calls_named("notification_show")[-1][2])
        log = (run_dir / "runner.log").read_text()
        self.assertIn("finish: the branch was rewritten or switched during the run", log)
        self.assertIn("recording the orchestrator's --commits", log)
        self.assertNotIn("does not match", log)

    def test_a_switch_to_a_branch_made_from_the_launch_records_the_orchestrators_commits(self):
        run_dir = self.reviewed_run(0, launched_now=True)       # launched on master, at its HEAD
        (self.repo / "a.txt").write_text("fixed during the run\n")
        git(self.repo, "commit", "-q", "-am", "fix during the run")
        fix = short(self.repo)
        git(self.repo, "switch", "-q", "-c", "other")           # the owner makes a branch here and switches to it
        for i in range(2):                                      # two commits of its own
            (self.repo / f"o{i}.txt").write_text("the other branch's own work\n")
            git(self.repo, "add", f"o{i}.txt")
            git(self.repo, "commit", "-q", "-m", f"the other branch's own work {i}")
        out = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None).finish([fix])
        self.assertEqual(out["commits"], [fix])                 # HEAD descends from the launch, yet other's own two are not the run's
        self.assertIn("коммитов 1", self.herdr.calls_named("notification_show")[-1][2])
        log = (run_dir / "runner.log").read_text()
        self.assertIn("finish: the branch was switched during the run (launched on master, now on other);"
                      " recording the orchestrator's --commits", log)
        self.assertNotIn("does not match", log)

    def test_a_run_launched_on_a_detached_head_that_stays_detached_records_the_commits_git_reports(self):
        git(self.repo, "switch", "-q", "--detach")
        run_dir = self.reviewed_run(0, launched_now=True)
        self.assertEqual(json.loads((run_dir / "run.json").read_text())["branch"], "HEAD")    # as launch records it
        (self.repo / "a.txt").write_text("fixed during the run\n")
        git(self.repo, "commit", "-q", "-am", "fix during the run")    # HEAD stays detached
        out = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None).finish([])
        self.assertEqual(out["commits"], [short(self.repo)])

    def test_a_merge_of_the_base_during_the_run_brings_none_of_the_bases_commits(self):
        git(self.repo, "switch", "-q", "-c", "feat")
        run_dir = self.reviewed_run(2, launched_now=True)       # two branch commits, then the launch
        git(self.repo, "switch", "-q", "master")
        for i in range(3):                                      # master moves on by three commits
            (self.repo / f"m{i}.txt").write_text("master moves on\n")
            git(self.repo, "add", f"m{i}.txt")
            git(self.repo, "commit", "-q", "-m", f"master moves on {i}")
        git(self.repo, "switch", "-q", "feat")
        git(self.repo, "merge", "-q", "--no-ff", "--no-edit", "master")   # the owner merges the base during the run
        merge = short(self.repo)
        (self.repo / "a.txt").write_text("fixed during the run\n")
        git(self.repo, "commit", "-q", "-am", "fix during the run")
        fix = short(self.repo)
        out = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None).finish([fix])
        self.assertEqual(out["commits"], [fix, merge])          # the owner's merge is a commit of the run; master's three are not
        self.assertIn("коммитов 2", self.herdr.calls_named("notification_show")[-1][2])

    def test_a_fix_commit_made_before_a_merge_of_the_base_stays_listed(self):
        git(self.repo, "switch", "-q", "-c", "feat")
        run_dir = self.reviewed_run(2, launched_now=True)       # two branch commits, then the launch
        (self.repo / "a.txt").write_text("first fix\n")
        git(self.repo, "commit", "-q", "-am", "first fix")
        fix1 = short(self.repo)
        git(self.repo, "switch", "-q", "master")
        for i in range(3):                                      # master moves on by three commits
            (self.repo / f"m{i}.txt").write_text("master moves on\n")
            git(self.repo, "add", f"m{i}.txt")
            git(self.repo, "commit", "-q", "-m", f"master moves on {i}")
        git(self.repo, "switch", "-q", "feat")
        git(self.repo, "merge", "-q", "--no-ff", "--no-edit", "master")   # the owner merges the base between two fixes
        merge = short(self.repo)
        (self.repo / "a.txt").write_text("second fix\n")
        git(self.repo, "commit", "-q", "-am", "second fix")
        fix2 = short(self.repo)
        out = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None).finish([fix1, fix2])
        # newest first: the fix made before the merge is on the first-parent line too; master's three are not
        self.assertEqual(out["commits"], [fix2, merge, fix1])
        self.assertIn("коммитов 3", self.herdr.calls_named("notification_show")[-1][2])

    def test_a_subject_with_a_cr_a_form_feed_and_a_line_separator_is_one_commit(self):
        run_dir = self.reviewed_run(0, launched_now=True)
        (self.repo / "a.txt").write_text("fixed during the run\n")
        git(self.repo, "commit", "-q", "-am", "fix\r one\x0c two\u2028 three")
        out = Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None).finish([])
        self.assertEqual(out["commits"], [short(self.repo)])

    def test_finish_removes_the_scratch_directory(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        (run_dir / "scratch" / "codex" / "copy").mkdir(parents=True)
        (run_dir / "scratch" / "codex" / "copy" / "x.go").write_text("package main\n")
        Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None).finish([])
        self.assertFalse((run_dir / "scratch").exists())
        self.assertIn("finish: removed scratch/", (run_dir / "runner.log").read_text())

    def test_finish_removes_scratch_with_a_read_only_directory_in_it(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        locked = run_dir / "scratch" / "codex" / "gomod" / "mod@v1"      # a Go module cache is read-only
        locked.mkdir(parents=True)
        (locked / "x.go").write_text("package main\n")
        locked.chmod(0o555)
        try:
            Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None).finish([])
            self.assertFalse((run_dir / "scratch").exists())
        finally:
            if locked.exists():
                locked.chmod(0o755)                                       # tearDown must be able to remove the temp dir

    def test_finish_removes_a_scratch_link_and_leaves_its_target_alone(self):
        run_dir = make_run(self.root, self.repo, reviewers=("codex",))
        target = self.root / "elsewhere"                                  # outside the run directory
        locked = target / "gomod"
        locked.mkdir(parents=True)
        (locked / "x.go").write_text("package main\n")
        locked.chmod(0o555)
        modes = {p: stat.S_IMODE(p.stat().st_mode) for p in (target, locked)}
        (run_dir / "scratch").symlink_to(target, target_is_directory=True)
        try:
            Runner(run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None).finish([])
            self.assertFalse((run_dir / "scratch").is_symlink())
            self.assertEqual({p: stat.S_IMODE(p.stat().st_mode) for p in (target, locked)}, modes)
            self.assertEqual((locked / "x.go").read_text(), "package main\n")
            self.assertIn("finish: scratch/ was a symlink", (run_dir / "runner.log").read_text())
        finally:
            if locked.exists():
                locked.chmod(0o755)                                       # tearDown must be able to remove the temp dir


class CollectBackgroundTest(RunnerBase):
    """collect looks at an idle or done reviewer without a valid review once more before it prompts or fails it."""

    def setUp(self):
        super().setUp()
        self.run_dir = make_run(self.root, self.repo, reviewers=("claude-opus", "codex"))
        self.r = Runner(self.run_dir, herdr=self.herdr, poll_sec=0, sleep=lambda s: None)
        self.r.start_reviewers()
        self.live = LiveWrappers(self)
        self.n = "hrtest-claude-opus"

    def busy(self, pid: int = 4242) -> None:
        self.live.hold(register_wrapper(self.run_dir, self.n, pid))

    def prompts(self) -> int:
        return len([c for c in self.herdr.calls_named("agent_prompt") if c[1] == self.n])

    def test_a_busy_reviewer_without_a_review_is_pending_and_not_prompted(self):
        self.r.status.set_agent_state(self.n, "done")                  # what the last wait stored
        self.busy()
        before = self.prompts()
        out = self.r.collect()
        self.assertIn(self.n, out["pending"])
        self.assertEqual(self.prompts(), before)
        a = self.r.status.agent(self.n)
        self.assertEqual((a["state"], a["collect_retries"]), ("working", 0))
        self.assertEqual(a["background"], "running its command: go test ./...")

    def test_a_second_miss_while_busy_does_not_fail_the_reviewer(self):
        self.r.status.set_agent_state(self.n, "idle")
        self.r.collect()                                               # the first miss: collect's re-prompt
        self.assertEqual(self.r.status.agent(self.n)["collect_retries"], 1)
        self.r.status.set_agent_state(self.n, "done")
        self.busy()
        out = self.r.collect()
        self.assertIn(self.n, out["pending"])
        self.assertEqual(out["failed"], {})
        self.assertEqual(self.r.status.agent(self.n)["state"], "working")

    def test_a_reviewer_working_again_is_not_prompted(self):
        self.r.status.set_agent_state(self.n, "done")
        self.herdr.agent_status[self.n] = ["working"]
        before = self.prompts()
        out = self.r.collect()
        self.assertIn(self.n, out["pending"])
        self.assertEqual(self.prompts(), before)
        self.assertEqual(self.r.status.agent(self.n)["collect_retries"], 0)

    def test_a_reviewer_herdr_cannot_report_stays_pending(self):
        self.r.status.set_agent_state(self.n, "idle")
        self.r.status.agent(self.n)["collect_retries"] = 1             # a second miss would fail it
        self.r.status.mark_agent(self.n)
        self.r.status.save()
        self.herdr.agent_get = lambda name: HerdrResult(False, 1, error_code="timeout", message="herdr timed out")
        out = self.r.collect()
        self.assertIn(self.n, out["pending"])
        self.assertEqual(out["failed"], {})
        self.assertEqual(self.r.status.agent(self.n)["state"], "idle")

    def test_a_reviewer_that_exited_meanwhile_is_reported_failed_at_once(self):
        self.r.status.set_agent_state(self.n, "idle")                  # what the last wait stored
        self.herdr.agent_status[self.n] = ["gone"]                     # it exited since, without a review
        out = self.r.collect()
        self.assertEqual(out["failed"], {self.n: "agent exited"})
        self.assertNotIn(self.n, out["pending"])
        self.assertEqual(self.r.status.agent(self.n)["state"], "gone")

    def test_a_busy_reviewer_with_a_valid_review_is_not_collected_yet(self):
        (self.run_dir / "reviews" / "claude-opus.md").write_text(GOOD_REVIEW)   # a draft, written before its tests
        self.r.status.set_agent_state(self.n, "done")                  # what the last wait stored
        self.busy()
        out = self.r.collect()
        self.assertIn(self.n, out["pending"])
        self.assertNotIn(self.n, out["collected"])
        self.assertEqual(self.r.status.agent(self.n)["state"], "working")

    def test_an_unknown_reviewer_with_a_valid_draft_and_a_live_wrapper_is_not_collected_yet(self):
        (self.run_dir / "reviews" / "claude-opus.md").write_text(GOOD_REVIEW)
        self.r.status.set_agent_state(self.n, "unknown")               # what the last wait stored
        self.herdr.agent_status[self.n] = ["unknown"]
        self.busy()
        out = self.r.collect()
        self.assertIn(self.n, out["pending"])
        self.assertNotIn(self.n, out["collected"])
        self.assertEqual(self.r.status.agent(self.n)["state"], "working")

    def test_an_unknown_reviewer_with_a_valid_review_and_nothing_running_is_collected(self):
        (self.run_dir / "reviews" / "claude-opus.md").write_text(GOOD_REVIEW)
        self.r.status.set_agent_state(self.n, "unknown")
        self.herdr.agent_status[self.n] = ["unknown"]
        self.assertIn(self.n, self.r.collect()["collected"])

    def test_a_reviewer_that_exited_meanwhile_with_a_valid_review_is_collected(self):
        (self.run_dir / "reviews" / "claude-opus.md").write_text(GOOD_REVIEW)
        self.r.status.set_agent_state(self.n, "idle")
        self.herdr.agent_status[self.n] = ["gone"]
        out = self.r.collect()
        self.assertIn(self.n, out["collected"])
        self.assertEqual(out["failed"], {})


class AgyPromptTest(RunnerBase):
    """agy's file dialog is invisible to herdr, which would accept a prompt and type it into the dialog."""

    def setUp(self):
        super().setUp()
        self.run_dir = make_run(self.root, self.repo, reviewers=("agy",), fixer="agy")
        self.n = "hrtest-agy"
        self.r = self.runner(self.run_dir)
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

    def prompts(self, name: str = "hrtest-agy") -> int:
        return len([c for c in self.herdr.calls_named("agent_prompt") if c[1] == name])

    def test_run_prompt_types_nothing_into_a_dialog(self):
        write_agy_state(self.run_dir, self.n, confirm=True)
        before = self.prompts()
        out = self.r.prompt(self.n, retry=True)
        self.assertEqual((out["state"], out["reason"]), ("blocked", "agy waits for a confirmation"))
        self.assertEqual(self.prompts(), before)
        self.assertEqual(int(self.r.status.agent(self.n).get("retries", 0)), 0)

    def test_an_answered_dialog_leaves_no_reason_after_a_prompt(self):
        write_agy_state(self.run_dir, self.n, confirm=True, context_window=1000000, seq=3)
        self.r.prompt(self.n)                                    # held: blocked, with the reason
        write_agy_state(self.run_dir, self.n, agent_state="idle", context_window=1000000, seq=4)  # dialog answered
        orig_prompt = self.herdr.agent_prompt

        def prompt_working(name, text, until=None, timeout_ms=None):
            if name == self.n:
                write_agy_state(self.run_dir, self.n, agent_state="working", context_window=1000000, seq=5)
            return orig_prompt(name, text, until=until, timeout_ms=timeout_ms)

        self.herdr.agent_prompt = prompt_working
        try:
            out = self.r.prompt(self.n)
        finally:
            self.herdr.agent_prompt = orig_prompt
        self.assertEqual((out["state"], out["reason"]), ("working", None))

    def test_a_held_revival_of_a_finished_agent_says_so(self):
        self.r.fail(self.n, "stuck")
        write_agy_state(self.run_dir, self.n, confirm=True)
        before = self.prompts()
        out = self.r.prompt(self.n)
        self.assertEqual((out["state"], out.get("held"), self.prompts()),
                         ("failed", "agy waits for a confirmation", before))

    def test_the_fixers_task_waits_while_a_dialog_is_up(self):
        write_agy_state(self.run_dir, "hrtest-fixer", agent_state="idle", context_window=1000000, seq=1)
        self.r.start_fixer()
        task = self.run_dir / "fix-auto.md"
        task.write_text("fix\n")
        write_agy_state(self.run_dir, "hrtest-fixer", confirm=True, context_window=1000000, seq=2)
        self.assertEqual(self.r.prompt("hrtest-fixer", file=str(task))["state"], "blocked")
        self.assertEqual(self.prompts("hrtest-fixer"), 0)

    def test_collect_records_failed_when_initial_agy_prompt_hits_error(self):
        a = self.r.status.agent(self.n)
        a["prompted"] = False
        self.r.status.set_agent_state(self.n, "idle")
        self.herdr.agent_status[self.n] = ["idle"]
        write_agy_state(self.run_dir, self.n, agent_state="idle", context_window=1000000, seq=3)
        orig_prompt = self.herdr.agent_prompt

        def prompt_error(name, text, until=None, timeout_ms=None):
            if name == self.n:
                write_agy_state(self.run_dir, self.n, agent_state="error", context_window=1000000, seq=4)
            return orig_prompt(name, text, until=until, timeout_ms=timeout_ms)

        self.herdr.agent_prompt = prompt_error
        try:
            out = self.r.collect()
        finally:
            self.herdr.agent_prompt = orig_prompt
        self.assertEqual(out["failed"], {self.n: "agy entered error state after prompt"})
        self.assertNotIn(self.n, out["pending"])
        self.assertEqual(self.r.status.agent(self.n)["state"], "failed")
        self.assertTrue(self.r.status.agent(self.n)["prompted"])

    def test_collect_retry_ignores_stale_error_and_succeeds_when_sensor_turns_working(self):
        self.r.status.set_agent_state(self.n, "idle")
        self.herdr.agent_status[self.n] = ["idle"]
        write_agy_state(self.run_dir, self.n, agent_state="error", context_window=1000000, seq=5)
        clock = FakeClock(
            on_sleep=lambda t: write_agy_state(
                self.run_dir, self.n, agent_state="working", context_window=1000000, seq=6
            ) if t == 1.0 else None
        )
        r = Runner(self.run_dir, herdr=self.herdr, poll_sec=0, clock=clock, sleep=clock.sleep)
        before = self.prompts()
        out = r.collect()
        self.assertIn(self.n, out["pending"])
        self.assertEqual(out["failed"], {})
        self.assertEqual(r.status.agent(self.n)["state"], "working")
        self.assertEqual(r.status.agent(self.n)["collect_retries"], 1)
        self.assertEqual(self.prompts(), before + 1)
        self.assertEqual(clock.t, 1.0)

    def test_fixer_run_prompt_retries_in_place_on_false_working(self):
        write_agy_state(self.run_dir, "hrtest-fixer", agent_state="idle", context_window=1000000, seq=1)
        self.herdr.screens["hrtest-fixer"] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        self.r.start_fixer()
        task = self.run_dir / "fix-auto.md"
        task.write_text("fix\n", encoding="utf-8")
        orig_prompt = self.herdr.agent_prompt
        attempts = {"n": 0}

        def prompt_false_then_working(name, text, until=None, timeout_ms=None):
            if name == "hrtest-fixer":
                attempts["n"] += 1
                if attempts["n"] == 2:
                    write_agy_state(self.run_dir, "hrtest-fixer", agent_state="working", context_window=1000000, seq=2)
            return orig_prompt(name, text, until=until, timeout_ms=timeout_ms)

        self.herdr.agent_prompt = prompt_false_then_working
        try:
            out = self.r.prompt("hrtest-fixer", file=str(task))
        finally:
            self.herdr.agent_prompt = orig_prompt
        self.assertEqual((out["state"], out["reason"]), ("working", None))
        self.assertEqual(self.prompts("hrtest-fixer"), 2)
        self.assertEqual(self.clock.t, 15.0)
        tab = self.r.status.agent("hrtest-fixer")["tab"]
        self.assertEqual(self.herdr.tab_labels[tab], "rv-hrtest: fixer ⏳")

    def test_a_dialog_that_appears_after_collects_look_gets_no_reprompt(self):
        self.r.status.set_agent_state(self.n, "done")
        self.herdr.agent_status[self.n] = ["done"]
        write_agy_state(self.run_dir, self.n)                 # idle at collect's look
        look, before = self.r._observe, self.prompts()

        def observe(name):
            result = look(name)
            write_agy_state(self.run_dir, name, confirm=True)  # the dialog comes up right after
            return result

        with mock.patch.object(self.r, "_observe", observe):
            out = self.r.collect()
        self.assertIn(self.n, out["pending"])
        self.assertEqual(self.prompts(), before)
        a = self.r.status.agent(self.n)
        self.assertEqual((a["state"], int(a.get("collect_retries", 0))), ("blocked", 0))

    def test_prompt_retry_and_revival_hold_when_confirm_appears_during_before_screen_read(self):
        # 1) Non-terminal prompt(..., retry=True): dialog opens during before_screen capture
        a = self.r.status.agent(self.n)
        a["prompted"] = False
        self.r.status.set_agent_state(self.n, "idle")
        write_agy_state(self.run_dir, self.n, agent_state="idle", context_window=1000000, seq=3)
        before = self.prompts()
        orig_read = self.herdr.agent_read

        def read_opens_confirm(agent, source="visible", lines=60):
            out = orig_read(agent, source=source, lines=lines)
            if agent == self.n:
                write_agy_state(self.run_dir, self.n, agent_state="tool_use", confirm=True, context_window=1000000, seq=4)
            return out

        self.herdr.agent_read = read_opens_confirm
        try:
            out = self.r.prompt(self.n, retry=True)
        finally:
            self.herdr.agent_read = orig_read
        self.assertEqual((out["state"], out.get("held"), self.prompts()), ("blocked", "agy waits for a confirmation", before))
        disk = self.r.status.agent(self.n)
        self.assertEqual(int(disk.get("retries", 0)), 0)
        self.assertFalse(disk["prompted"])

        # 2) Terminal revival: state stays failed and returns held without spending retries or sending prompt
        self.r.fail(self.n, "stuck")
        write_agy_state(self.run_dir, self.n, agent_state="idle", context_window=1000000, seq=5)
        before_rev = self.prompts()
        self.herdr.agent_read = read_opens_confirm
        try:
            out_rev = self.r.prompt(self.n, retry=True)
        finally:
            self.herdr.agent_read = orig_read
        self.assertEqual((out_rev["state"], out_rev.get("held"), self.prompts()),
                         ("failed", "agy waits for a confirmation", before_rev))
        self.assertEqual(int(self.r.status.agent(self.n).get("retries", 0)), 0)

    def test_collect_retry_holds_without_consuming_quota_when_confirm_appears_during_before_screen_read(self):
        self.r.status.set_agent_state(self.n, "done")
        self.herdr.agent_status[self.n] = ["done"]
        write_agy_state(self.run_dir, self.n, agent_state="idle", context_window=1000000, seq=3)
        before = self.prompts()
        orig_read = self.herdr.agent_read

        def read_opens_confirm(agent, source="visible", lines=60):
            out = orig_read(agent, source=source, lines=lines)
            if agent == self.n:
                write_agy_state(self.run_dir, self.n, agent_state="tool_use", confirm=True, context_window=1000000, seq=4)
            return out

        self.herdr.agent_read = read_opens_confirm
        try:
            out = self.r.collect()
        finally:
            self.herdr.agent_read = orig_read
        self.assertIn(self.n, out["pending"])
        self.assertEqual(out["failed"], {})
        self.assertEqual(self.prompts(), before)
        a = self.r.status.agent(self.n)
        self.assertEqual((a["state"], a["reason"], int(a.get("collect_retries", 0))),
                         ("blocked", "agy waits for a confirmation", 0))

    def test_fixer_login_or_trust_screen_before_first_prompt_is_refused_without_sending(self):
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        for label, dialog_screen, expected_refusal in (
            ("login", AGY_LOGIN_METHOD, AGY_LOGIN_REFUSAL),
            ("trust", AGY_TRUST_SCREEN, AGY_TRUST_REFUSAL),
        ):
            with self.subTest(dialog=label):
                run_dir = make_run(self.root / f"fixer-before-{label}", self.repo, reviewers=("codex",), fixer="agy")
                herdr = FakeHerdr()
                herdr.tab_labels["w1:t1"] = "rv-hrtest: orch"
                herdr.screens["hrtest-fixer"] = tui
                write_agy_state(run_dir, "hrtest-fixer", agent_state="idle", context_window=1000000, seq=1)
                clock = FakeClock()
                r = Runner(run_dir, herdr=herdr, poll_sec=0, clock=clock, sleep=clock.sleep)
                r.start_reviewers()
                fx = r.start_fixer()
                self.assertEqual(fx["state"], "idle")

                # Login or trust dialog appears between start-fixer and the first run prompt --file.
                herdr.screens["hrtest-fixer"] = dialog_screen
                herdr.pane_screens["w1:p3"] = dialog_screen
                task = run_dir / "fix-auto.md"
                task.write_text("fix\n", encoding="utf-8")
                out = r.prompt("hrtest-fixer", file=str(task), retry=True)
                self.assertEqual((out["state"], out["reason"]), ("failed", expected_refusal))
                self.assertNotIn("held", out)
                self.assertEqual([c for c in herdr.calls_named("agent_prompt") if c[1] == "hrtest-fixer"], [])
                disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["agents"]["hrtest-fixer"]
                self.assertFalse(disk["prompted"])
                self.assertEqual(disk["retries"], 0)
                self.assertEqual(disk["last_screen"], dialog_screen)
                log_text = (run_dir / "runner.log").read_text(encoding="utf-8")
                self.assertIn(f"hrtest-fixer: startup dialog refused before prompt: {expected_refusal}", log_text)

    def test_mid_session_quoted_dialog_phrases_are_not_refused_and_stall_without_failing(self):
        for label, quoted_screen in (
            ("quoted_login", f"Reviewing dialogs.py:\n{AGY_LOGIN_METHOD}\n>\n"),
            ("quoted_trust", f"Reviewing dialogs.py:\n{AGY_TRUST_SCREEN}\n>\n"),
        ):
            with self.subTest(case=label):
                # Reviewer is already prompted with context_window=1000000 (setUp).
                self.r.status.set_agent_state(self.n, "idle")
                write_agy_state(self.run_dir, self.n, agent_state="idle", context_window=1000000, seq=10)
                self.herdr.screens[self.n] = quoted_screen
                before = self.prompts()

                # 1) Mid-session prompt succeeds when sensor turns working (not refused before prompt).
                orig_prompt = self.herdr.agent_prompt

                def prompt_working(name, text, until=None, timeout_ms=None):
                    if name == self.n:
                        write_agy_state(self.run_dir, self.n, agent_state="working", context_window=1000000, seq=11)
                    return orig_prompt(name, text, until=until, timeout_ms=timeout_ms)

                self.herdr.agent_prompt = prompt_working
                try:
                    out_ok = self.r.prompt(self.n)
                finally:
                    self.herdr.agent_prompt = orig_prompt
                self.assertEqual(out_ok["state"], "working")
                self.assertEqual(self.prompts(), before + 1)

                # 2) Mid-session stall with quoted phrase on screen stays prompt_stalled without retrying or failing.
                self.r.status.set_agent_state(self.n, "idle")
                write_agy_state(self.run_dir, self.n, agent_state="idle", context_window=1000000, seq=12)
                self.herdr.prompt_errors[self.n] = ("agent_prompt_stalled", "no activity")
                before_stall = self.prompts()
                out_stall = self.r.prompt(self.n)
                self.assertEqual(out_stall["state"], "prompt_stalled")
                self.assertEqual(self.prompts(), before_stall + 1)
                log_text = (self.run_dir / "runner.log").read_text(encoding="utf-8")
                self.assertIn(
                    f"{self.n}: dialog phrase seen on screen after stalled prompt mid-session; not retrying",
                    log_text,
                )
                self.assertNotIn("screen could not be read after stalled prompt", log_text)

    def test_mid_session_zero_context_window_with_login_screen_is_refused_without_spending_quotas(self):
        # 1) prompt(..., retry=True) refuses without sending or spending retries when context_window == 0.
        self.r.status.set_agent_state(self.n, "idle")
        write_agy_state(self.run_dir, self.n, agent_state="idle", context_window=0, seq=20)
        self.herdr.screens[self.n] = AGY_LOGIN_METHOD
        self.herdr.pane_screens["w1:p2"] = AGY_LOGIN_METHOD
        before = self.prompts()
        out = self.r.prompt(self.n, retry=True)
        self.assertEqual((out["state"], out["reason"]), ("failed", AGY_LOGIN_REFUSAL))
        self.assertNotIn("held", out)
        self.assertEqual(self.prompts(), before)
        self.assertEqual(int(self.r.status.agent(self.n).get("retries", 0)), 0)

        # 2) collect() retry also refuses without sending or consuming collect_retries when context_window == 0.
        self.r.status.set_agent_state(self.n, "done")
        self.herdr.agent_status[self.n] = ["done"]
        write_agy_state(self.run_dir, self.n, agent_state="idle", context_window=0, seq=21)
        before_collect = self.prompts()
        collected = self.r.collect()
        self.assertEqual(collected["failed"], {self.n: AGY_LOGIN_REFUSAL})
        self.assertEqual(collected["pending"], [])
        self.assertEqual(self.prompts(), before_collect)
        self.assertEqual(int(self.r.status.agent(self.n).get("collect_retries", 0)), 0)

    def test_collect_neither_reprompts_nor_fails_a_busy_agy_reviewer(self):
        self.r.status.set_agent_state(self.n, "idle")
        self.r.status.agent(self.n)["collect_retries"] = 1     # a second miss would fail it
        self.r.status.mark_agent(self.n)
        self.r.status.save()
        self.herdr.agent_status[self.n] = ["done"]
        write_agy_state(self.run_dir, self.n, tasks=1)
        out = self.r.collect()
        self.assertIn(self.n, out["pending"])
        self.assertEqual(out["failed"], {})
        self.assertEqual(self.r.status.agent(self.n)["state"], "working")

    def test_a_review_written_while_agys_tasks_run_is_not_collected_yet(self):
        (self.run_dir / "reviews" / "agy.md").write_text(GOOD_REVIEW)
        self.r.status.set_agent_state(self.n, "done")
        self.herdr.agent_status[self.n] = ["done"]
        write_agy_state(self.run_dir, self.n, tasks=1)
        out = self.r.collect()
        self.assertEqual((self.n in out["pending"], self.n in out["collected"]), (True, False))

    def agy_orchestrator(self):
        self.r.status.set("orchestrator", {"name": "hrtest-orch", "profile": "agy", "kind": "agy",
                                           "tab": "w1:t1", "pane": "w1:p1"})
        self.r.status.save()

    def test_autodecide_reports_an_agy_orchestrator_waiting_for_a_confirmation(self):
        self.agy_orchestrator()
        write_agy_state(self.run_dir, "hrtest-orch", confirm=True)
        out = self.r.autodecide()
        self.assertEqual((out["autodecide"], out.get("orchestrator_confirm")), (True, True))
        write_agy_state(self.run_dir, "hrtest-orch")
        self.assertNotIn("orchestrator_confirm", self.r.autodecide())

    def test_autodecide_says_nothing_of_a_claude_orchestrator(self):
        write_agy_state(self.run_dir, "hrtest-orch", confirm=True)
        self.assertNotIn("orchestrator_confirm", self.r.autodecide())

    def test_the_auto_decide_skill_does_not_type_into_an_agy_dialog(self):
        text = (PACKAGE_ROOT / "skills" / "auto-decide" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn('`"orchestrator_confirm": true`', text)

if __name__ == "__main__":
    unittest.main()
