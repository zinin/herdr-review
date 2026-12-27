import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from herdr_review import agy
from herdr_review.config import parse_config
from herdr_review.design_review import (
    DesignReviewError,
    DesignReviewOptions,
    DesignReviewWorkflow,
    prepare_design_review,
)
from herdr_review.herdr import HerdrResult
from herdr_review.kinds import OPENCODE_CONFIG_NAME, opencode_config
from herdr_review.pool import RunnerError
from tests.unit.fakeherdr import FakeHerdr
from tests.unit.test_agy import FakeClock

RAW = {
    "profiles": {
        "claude-opus": {"kind": "claude", "args": ["--model", "opus"], "env": {"ANTHROPIC_AUTH_TOKEN": "s3cret"}},
        "codex": {"kind": "codex", "args": ["-m", "gpt-5.5"]},
        "ghost": {"kind": "nosuchbinary"},
    },
    "presets": {
        "default": {"reviewers": ["claude-opus", "codex"], "orchestrator": "claude-opus", "fixer": "codex"},
        "quick": {"reviewers": ["codex"], "orchestrator": "claude-opus", "fixer": "codex"},
    },
    "settings": {"checkin_sec": 7},
}
ENV = {"HERDR_ENV": "1", "HERDR_WORKSPACE_ID": "w1"}
VALID_DESIGN_REVIEW = (
    "### Strengths\n"
    "Clear module boundaries in `herdr_review/session.py:1`.\n\n"
    "### Critical Issues\n"
    "None.\n\n"
    "### Important Issues\n"
    "- **Section 6.2** Handle `report.md` samefile copy safely.\n\n"
    "### Minor Issues\n"
    "None.\n\n"
    "### Assessment\n\n"
    "**Ready to proceed:** With fixes\n\n"
    "**Reasoning:** Core architecture fits the existing pool engine; one edge case needs a guard.\n"
)
UNEDITED_PLACEHOLDER_REVIEW = (
    "### Strengths\n"
    "Good structure.\n\n"
    "### Critical Issues\n"
    "None.\n\n"
    "### Important Issues\n"
    "None.\n\n"
    "### Minor Issues\n"
    "None.\n\n"
    "### Assessment\n\n"
    "**Ready to proceed:** [Yes / No / With fixes]\n\n"
    "**Reasoning:** [1-2 sentences explaining the verdict]\n"
)


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def make_repo(d: Path) -> Path:
    repo = d / "My Project"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "master")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "T")
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "switch", "-q", "-c", "feat/x")
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    git(repo, "commit", "-q", "-am", "change")
    return repo


def which_ok(kind: str) -> str | None:
    return None if kind == "nosuchbinary" else f"/usr/bin/{kind}"


class DesignReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = make_repo(self.root)
        self.cfg = parse_config(RAW, {})
        self.cfg.settings.runs_dir = self.root / "runs"
        self.herdr = FakeHerdr()
        self.runner = self.root / "bin" / "herdr-review"
        self.runner.parent.mkdir()
        self.runner.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        patcher = mock.patch("herdr_review.pool.load_config", return_value=self.cfg)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def make_workflow(self, run_dir: Path, herdr: FakeHerdr | None = None) -> DesignReviewWorkflow:
        return DesignReviewWorkflow(run_dir, herdr=herdr or self.herdr, poll_sec=0, sleep=lambda s: None)

    def test_validation_requires_target_and_rejects_mutually_exclusive_notes_or_missing_files(self):
        design = self.repo / "design.md"
        design.write_text("# Design\n", encoding="utf-8")
        notes_file = self.root / "notes.md"
        notes_file.write_text("Focus on races.\n", encoding="utf-8")

        # 1. None of design / plan / draft_file provided
        with self.assertRaises(DesignReviewError) as ctx:
            prepare_design_review(
                DesignReviewOptions(),
                self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok,
            )
        self.assertIn("design", str(ctx.exception).lower())

        # 2. Both notes and notes_file provided
        with self.assertRaises(DesignReviewError) as ctx:
            prepare_design_review(
                DesignReviewOptions(design=str(design), notes="inline", notes_file=str(notes_file)),
                self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok,
            )
        self.assertIn("mutually exclusive", str(ctx.exception).lower())

        # 3. Missing files for every file option (and directory / unknown ~user instead of regular file)
        missing = str(self.root / "does-not-exist.md")
        as_dir = str(self.root / "a-dir")
        Path(as_dir).mkdir()
        bad_cases = [
            DesignReviewOptions(design=missing),
            DesignReviewOptions(plan=missing),
            DesignReviewOptions(draft_file=missing),
            DesignReviewOptions(design=str(design), context_file=missing),
            DesignReviewOptions(design=str(design), notes_file=missing),
            DesignReviewOptions(design="~nosuchuser_herdr_review/design.md"),
        ]
        for opts in bad_cases:
            with self.subTest(opts=opts), self.assertRaises(DesignReviewError):
                prepare_design_review(opts, self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok)

        with self.assertRaises(DesignReviewError) as ctx:
            prepare_design_review(
                DesignReviewOptions(design=as_dir),
                self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok,
            )
        self.assertIn("not found or not a regular file", str(ctx.exception))

        # 4. Non-git $HOME is refused
        fake_home = self.root / "fake_home"
        fake_home.mkdir()
        home_design = fake_home / "design.md"
        home_design.write_text("# Home design\n", encoding="utf-8")
        with self.assertRaises(DesignReviewError) as ctx:
            prepare_design_review(
                DesignReviewOptions(design=str(home_design)),
                self.cfg, self.herdr, {**ENV, "HOME": str(fake_home)}, fake_home, self.runner, which=which_ok,
            )
        self.assertIn("outside git", str(ctx.exception).lower())

        # 5. Reviewer selection errors: duplicate, unknown profile, unknown preset, no usable executables
        for opts in (
            DesignReviewOptions(design=str(design), reviewers=["codex", "codex"]),
            DesignReviewOptions(design=str(design), reviewers=["no-such-profile"]),
            DesignReviewOptions(design=str(design), preset="no-such-preset"),
            DesignReviewOptions(design=str(design), reviewers=["ghost"]),
        ):
            with self.subTest(opts=opts), self.assertRaises(DesignReviewError):
                prepare_design_review(opts, self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok)

        # No run directory should have been created by any failed preflight
        self.assertFalse(self.cfg.settings.runs_dir.exists())

    def test_prepare_stages_external_docs_renders_prompts_and_updates_latest_design_review_only(self):
        # Force cfg.settings.layout = "grid" to verify design-review ignores it and always writes "tabs".
        self.cfg.settings.layout = "grid"

        ext = self.root / "external"
        ext.mkdir()
        ext_design = ext / "spec.md"
        ext_design.write_text("# External Design Spec\n", encoding="utf-8")
        ext_draft = ext / "brainstorm-draft.md"
        ext_draft.write_text("# Rough Draft\n", encoding="utf-8")
        ext_context = ext / "session-context.md"
        ext_context.write_text("Settled decision: keep backward compatibility.\n", encoding="utf-8")
        ext_notes = ext / "focus-notes.md"
        ext_notes.write_text("Check `os.path.samefile` and $PATH handling.\n", encoding="utf-8")

        in_repo_plan = self.repo / "docs" / "plan.md"
        in_repo_plan.parent.mkdir(parents=True)
        in_repo_plan.write_text("# Implementation Plan\n", encoding="utf-8")

        # Seed an existing code-review `latest` symlink to ensure design-review leaves it untouched.
        from herdr_review.session import project_slug
        project_dir = self.cfg.settings.runs_dir / project_slug(self.repo)
        project_dir.mkdir(parents=True)
        existing_review_target = "20261203-090000-hr0001"
        (project_dir / "latest").symlink_to(existing_review_target)

        opts = DesignReviewOptions(
            reviewers=["claude-opus", "codex", "ghost"],
            design=str(ext_design),
            plan="docs/plan.md",
            draft_file=str(ext_draft),
            context_file=str(ext_context),
            notes_file=str(ext_notes),
            autodecide=True,
        )
        res = prepare_design_review(opts, self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok)

        self.assertTrue(res["run_id"].startswith("dr"))
        self.assertEqual(len(res["run_id"]), 6)
        run_dir = Path(res["run_dir"])
        self.assertTrue(run_dir.is_dir())
        self.assertEqual(res["layout"], "tabs")
        self.assertEqual(res["reviewers"], ["claude-opus", "codex"])
        self.assertEqual(res["skipped"], ["ghost"])
        self.assertTrue(res["autodecide"])
        self.assertTrue(any("ghost" in w for w in res["warnings"]))

        # Verify run.json metadata and docs recording
        run_meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_meta["run_kind"], "design-review")
        self.assertEqual(run_meta["layout"], "tabs")
        self.assertTrue(run_meta["is_git"])
        self.assertEqual(run_meta["repo"], str(self.repo))
        self.assertEqual(run_meta["branch"], "feat/x")
        self.assertTrue(run_meta["autodecide"])

        # External docs staged under <run_dir>/docs/<role>.md with mode 0o600
        for role, src_file, expected_text in (
            ("design", ext_design, "# External Design Spec\n"),
            ("draft", ext_draft, "# Rough Draft\n"),
            ("context", ext_context, "Settled decision: keep backward compatibility.\n"),
            ("notes", ext_notes, "Check `os.path.samefile` and $PATH handling.\n"),
        ):
            staged_path = run_dir / "docs" / f"{role}.md"
            self.assertTrue(staged_path.is_file(), f"missing staged {staged_path}")
            self.assertEqual(staged_path.read_text(encoding="utf-8"), expected_text)
            self.assertEqual(stat.S_IMODE(staged_path.stat().st_mode), 0o600)
            self.assertEqual(run_meta["docs"][role]["original"], str(src_file.resolve()))
            self.assertEqual(run_meta["docs"][role]["staged"], str(staged_path))

        # In-repo plan is NOT staged
        self.assertFalse((run_dir / "docs" / "plan.md").exists())
        self.assertEqual(run_meta["docs"]["plan"]["original"], str(in_repo_plan.resolve()))
        self.assertIsNone(run_meta["docs"]["plan"]["staged"])

        # Reviewer prompts rendered with zero unfilled placeholders
        for profile in ("claude-opus", "codex"):
            prompt_path = run_dir / "prompts" / f"{profile}.md"
            self.assertTrue(prompt_path.is_file())
            text = prompt_path.read_text(encoding="utf-8")
            self.assertNotIn("{", text)
            self.assertIn(str(self.repo), text)
            self.assertIn(str(run_dir / "docs" / "design.md"), text)
            self.assertIn(str(run_dir / "docs" / "draft.md"), text)
            self.assertIn(str(run_dir / "docs" / "context.md"), text)
            self.assertIn(str(in_repo_plan.resolve()), text)
            self.assertIn("Check `os.path.samefile` and $PATH handling.", text)
            self.assertIn(f'git clone "{self.repo}" "{run_dir / "scratch" / profile}/repo"', text)
            self.assertIn("**Ready to proceed:** [Yes / No / With fixes]", text)
        self.assertFalse((run_dir / "prompts" / "ghost.md").exists())

        # Caller prompt rendered and explicitly instructs editing original paths
        caller_path = run_dir / "caller.md"
        self.assertEqual(res["caller_prompt"], str(caller_path))
        caller_text = caller_path.read_text(encoding="utf-8")
        self.assertNotIn("{", caller_text)
        self.assertIn(str(ext_design.resolve()), caller_text)
        self.assertIn(str(in_repo_plan.resolve()), caller_text)
        self.assertIn(str(run_dir / "docs" / "design.md"), caller_text)
        self.assertIn("git repository: `true`", caller_text)
        self.assertIn("initial autodecide: true", caller_text)
        self.assertIn(f"{res['run_id']}-claude-opus", caller_text)
        self.assertIn(f"{res['run_id']}-codex", caller_text)
        self.assertNotIn("ghost", caller_text)

        # latest-design-review updated; latest untouched!
        self.assertEqual(os.readlink(project_dir / "latest-design-review"), run_dir.name)
        self.assertEqual(os.readlink(project_dir / "latest"), existing_review_target)

        # status.json initialized in "starting" phase
        st = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st["phase"], "starting")
        self.assertEqual(st["layout"], "tabs")
        self.assertIsNone(st["tree_hash_before"])

    def test_two_step_workflow_start_wait_collect_reviews_and_finish_in_git_repo(self):
        self.cfg.settings.close_agents_on_finish = True
        design = self.repo / "design.md"
        design.write_text("# Design\n", encoding="utf-8")
        res = prepare_design_review(
            DesignReviewOptions(design=str(design)),
            self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok, run_id="dr0001",
        )
        run_dir = Path(res["run_dir"])
        wf = self.make_workflow(run_dir)

        # Step 2: start_reviewers records tree_hash_before and creates semantic dr tabs with role="reviewer"
        started = wf.start_reviewers()
        self.assertIn("dr0001-claude-opus", started["agents"])
        self.assertIn("dr0001-codex", started["agents"])
        st = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st["phase"], "reviewing")
        self.assertTrue(st["tree_hash_before"])
        for name in ("dr0001-claude-opus", "dr0001-codex"):
            self.assertEqual(st["agents"][name]["role"], "reviewer")
            self.assertEqual(st["agents"][name]["state"], "working")
        labels = [c[3] for c in self.herdr.calls_named("tab_create")]
        self.assertEqual(labels, ["dr x: claude-opus", "dr x: codex"])

        # Wait until settled
        self.herdr.agent_status["dr0001-claude-opus"] = ["done"]
        self.herdr.agent_status["dr0001-codex"] = ["done"]
        waited = wf.wait()
        self.assertTrue(waited["settled"])

        # Write one valid review and one unedited design-reviewer.md placeholder review, plus mutate repo for drift
        (run_dir / "reviews" / "claude-opus.md").write_text(VALID_DESIGN_REVIEW, encoding="utf-8")
        (run_dir / "reviews" / "codex.md").write_text(UNEDITED_PLACEHOLDER_REVIEW, encoding="utf-8")
        (self.repo / "a.txt").write_text("drifted!\n", encoding="utf-8")

        # Collect #1: rejects design-reviewer.md placeholders (re-prompts once) and reports non-blocking git drift
        col1 = wf.collect()
        self.assertEqual(col1["collected"], ["dr0001-claude-opus"])
        self.assertEqual(col1["pending"], ["dr0001-codex"])
        self.assertEqual(col1["failed"], {})
        self.assertTrue(col1["drift"])
        self.assertIn("a.txt", col1["drift_status"])
        self.assertIn("### Assessment has no content", self.herdr.calls_named("agent_prompt")[-1][2])

        # Collect #2: codex writes valid review and settles
        (run_dir / "reviews" / "codex.md").write_text(VALID_DESIGN_REVIEW + "\nExtra note.\n", encoding="utf-8")
        self.herdr.agent_status["dr0001-codex"] = ["done"]
        wf.wait(agent="dr0001-codex")
        col2 = wf.collect()
        self.assertEqual(sorted(col2["collected"]), ["dr0001-claude-opus", "dr0001-codex"])
        self.assertEqual(col2["pending"], [])
        self.assertEqual(col2["failed"], {})
        self.assertTrue(col2["drift"])

        # reviews() and caller() return exact file contents
        revs = wf.reviews()
        self.assertEqual(revs["missing"], [])
        self.assertEqual(
            revs["reviews"]["claude-opus"],
            {"path": str(run_dir / "reviews" / "claude-opus.md"), "content": VALID_DESIGN_REVIEW},
        )
        self.assertEqual(
            revs["reviews"]["codex"],
            {"path": str(run_dir / "reviews" / "codex.md"), "content": VALID_DESIGN_REVIEW + "\nExtra note.\n"},
        )
        caller_out = wf.caller()
        self.assertEqual(caller_out["path"], str(run_dir / "caller.md"))
        self.assertEqual(caller_out["content"], (run_dir / "caller.md").read_text(encoding="utf-8"))

        # Plant scratch file to ensure finish removes scratch/
        scratch_artifact = run_dir / "scratch" / "codex" / "experiment.txt"
        scratch_artifact.write_text("temp\n", encoding="utf-8")

        # finish() must never call _log_commits(), sends design-review notification, closes tabs, removes scratch/
        with mock.patch.object(DesignReviewWorkflow, "_log_commits", side_effect=AssertionError("must not call _log_commits")):
            fin = wf.finish()
        self.assertEqual(fin["phase"], "finished")
        self.assertEqual(fin["reviews"], 2)
        self.assertEqual(len(fin["closed"]), 2)
        self.assertEqual(len(self.herdr.calls_named("tab_close")), 2)
        self.assertFalse((run_dir / "scratch").exists())
        notifs = self.herdr.calls_named("notification_show")
        self.assertEqual(notifs[-1], ("notification_show", "herdr-review: дизайн-ревью готово", "x: отзывов 2", "done"))
        final_st = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(final_st["phase"], "finished")
        self.assertFalse(final_st["waiting_for_user"])

        # Also verify close_agents_on_finish=False leaves tabs open
        self.cfg.settings.close_agents_on_finish = False
        herdr2 = FakeHerdr()
        res2 = prepare_design_review(
            DesignReviewOptions(design=str(design), reviewers=["codex"]),
            self.cfg, herdr2, ENV, self.repo, self.runner, which=which_ok, run_id="dr0002",
        )
        wf2 = self.make_workflow(Path(res2["run_dir"]), herdr=herdr2)
        wf2.start_reviewers()
        fin2 = wf2.finish()
        self.assertEqual(fin2["closed"], [])
        self.assertEqual(herdr2.calls_named("tab_close"), [])
        self.assertFalse((Path(res2["run_dir"]) / "scratch").exists())

    def test_non_git_workspace_skips_drift_and_renders_non_git_prompt(self):
        plain_dir = self.root / "greenfield-app"
        plain_dir.mkdir()
        design = plain_dir / "design.md"
        design.write_text("# Greenfield Design\n", encoding="utf-8")

        res = prepare_design_review(
            DesignReviewOptions(design=str(design), reviewers=["codex"]),
            self.cfg, self.herdr, ENV, plain_dir, self.runner, which=which_ok, run_id="drng01",
        )
        run_dir = Path(res["run_dir"])
        run_meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertFalse(run_meta["is_git"])
        self.assertIsNone(run_meta["branch"])
        self.assertEqual(run_meta["repo"], str(plain_dir.resolve()))

        prompt_text = (run_dir / "prompts" / "codex.md").read_text(encoding="utf-8")
        hard_rules = prompt_text[prompt_text.index("## Hard Rules"):prompt_text.index("## Heavy Commands")]
        self.assertIn("not a git repository", hard_rules)
        self.assertNotIn("git clone", hard_rules)
        self.assertNotIn("git diff", hard_rules)
        self.assertNotIn("git worktree add", hard_rules)
        caller_text = (run_dir / "caller.md").read_text(encoding="utf-8")
        self.assertIn("git repository: `false`", caller_text)

        wf = self.make_workflow(run_dir)
        with mock.patch("herdr_review.pool.gitutil.tree_hash", side_effect=AssertionError("must not call tree_hash")):
            wf.start_reviewers()
            st = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
            self.assertIsNone(st["tree_hash_before"])

            # Modify file in plain_dir — drift check must be skipped
            (plain_dir / "extra.txt").write_text("new file\n", encoding="utf-8")
            (run_dir / "reviews" / "codex.md").write_text(VALID_DESIGN_REVIEW, encoding="utf-8")
            self.herdr.agent_status["drng01-codex"] = ["done"]
            wf.wait()
            col = wf.collect()
            self.assertEqual(col["collected"], ["drng01-codex"])
            self.assertFalse(col["drift"])
            self.assertEqual(col["drift_status"], "")

            fin = wf.finish()
            self.assertEqual(fin["phase"], "finished")
            self.assertEqual(fin["reviews"], 1)
            self.assertFalse((run_dir / "scratch").exists())

    def test_start_fixer_rejected_on_design_review(self):
        design = self.repo / "design.md"
        design.write_text("# Design\n", encoding="utf-8")
        res = prepare_design_review(
            DesignReviewOptions(design=str(design), reviewers=["codex"]),
            self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok, run_id="drfx01",
        )
        wf = self.make_workflow(Path(res["run_dir"]))
        with self.assertRaises(RunnerError):
            wf.start_fixer()

    def test_finish_report_file_copies_handles_samefile_and_rejects_invalid(self):
        design = self.repo / "design.md"
        design.write_text("# Design\n", encoding="utf-8")
        res = prepare_design_review(
            DesignReviewOptions(design=str(design), reviewers=["codex"]),
            self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok, run_id="drrp01",
        )
        run_dir = Path(res["run_dir"])
        wf = self.make_workflow(run_dir)
        wf.start_reviewers()

        # Invalid report_file (missing, directory, or unknown ~user) must fail BEFORE transitioning phase or removing scratch
        with self.assertRaises(RunnerError):
            wf.finish(report_file=str(self.root / "no-such-report.md"))
        with self.assertRaises(RunnerError):
            wf.finish(report_file=str(self.root))
        with self.assertRaises(RunnerError):
            wf.finish(report_file="~nosuchuser_herdr_review/report.md")
        self.assertEqual(json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["phase"], "reviewing")
        self.assertTrue((run_dir / "scratch").exists())

        # A directory in cwd with the same relative name must NOT shadow a regular report file in self.repo
        other_cwd = self.root / "other-cwd"
        (other_cwd / "rel-report.md").mkdir(parents=True)
        (self.repo / "rel-report.md").write_text("# Repo Relative Report\n", encoding="utf-8")
        prev_cwd = Path.cwd()
        os.chdir(other_cwd)
        try:
            self.assertEqual(wf._resolve_report_file("rel-report.md"), (self.repo / "rel-report.md").resolve())
        finally:
            os.chdir(prev_cwd)

        # Copying from inside scratch/ must happen BEFORE scratch/ is deleted
        scratch_report = run_dir / "scratch" / "final-report.md"
        scratch_report.write_text("# Final Report\nAll clear.\n", encoding="utf-8")
        fin = wf.finish(report_file=str(scratch_report))
        report_dest = run_dir / "report.md"
        self.assertEqual(fin["report"], str(report_dest))
        self.assertEqual(report_dest.read_text(encoding="utf-8"), "# Final Report\nAll clear.\n")
        self.assertFalse((run_dir / "scratch").exists())

        # Passing report.md onto itself must be a clean no-op (samefile guard)
        fin_same = wf.finish(report_file=str(report_dest))
        self.assertEqual(fin_same["report"], str(report_dest))
        self.assertEqual(report_dest.read_text(encoding="utf-8"), "# Final Report\nAll clear.\n")

    def test_finish_report_file_replaces_symlink_without_touching_target(self):
        design = self.repo / "design.md"
        design.write_text("# Design\n", encoding="utf-8")
        res = prepare_design_review(
            DesignReviewOptions(design=str(design), reviewers=["codex"]),
            self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok, run_id="drsy01",
        )
        run_dir = Path(res["run_dir"])
        wf = self.make_workflow(run_dir)
        wf.start_reviewers()

        outside = self.root / "outside-victim.txt"
        outside.write_text("original secret content\n", encoding="utf-8")
        outside.chmod(0o644)
        report_dest = run_dir / "report.md"
        report_dest.symlink_to(outside)

        report_src = self.root / "new-report.md"
        report_src.write_text("# Design Review Report\nOK.\n", encoding="utf-8")

        fin = wf.finish(report_file=str(report_src))
        self.assertEqual(fin["report"], str(report_dest))
        self.assertEqual(outside.read_text(encoding="utf-8"), "original secret content\n")
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o644)
        self.assertFalse(report_dest.is_symlink())
        self.assertTrue(report_dest.is_file())
        self.assertEqual(report_dest.read_text(encoding="utf-8"), "# Design Review Report\nOK.\n")
        self.assertEqual(stat.S_IMODE(report_dest.stat().st_mode), 0o600)

    def test_start_reviewers_placement_failure_rolls_back_and_aborts(self):
        design = self.repo / "design.md"
        design.write_text("# Design\n", encoding="utf-8")
        res = prepare_design_review(
            DesignReviewOptions(design=str(design), reviewers=["claude-opus", "codex"]),
            self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok, run_id="drab01",
        )
        run_dir = Path(res["run_dir"])
        real_tab_create = self.herdr.tab_create
        calls = {"n": 0}

        def fail_second(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                return HerdrResult(False, 1, error_code="herdr_failed", message="boom")
            return real_tab_create(*args, **kwargs)

        self.herdr.tab_create = fail_second
        wf = self.make_workflow(run_dir)
        with self.assertRaises(RunnerError) as ctx:
            wf.start_reviewers()
        self.assertIn(f"Run directory: {run_dir}", str(ctx.exception))
        # First tab rolled back
        self.assertEqual(len(self.herdr.calls_named("tab_close")), 1)
        st = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st["phase"], "aborted")
        self.assertEqual(st["agents"], {})
        self.assertIn("boom", st["abort_reason"])

    def test_reviews_reports_missing_for_unstarted_and_failed_reviewers(self):
        design = self.repo / "design.md"
        design.write_text("# Design\n", encoding="utf-8")
        res = prepare_design_review(
            DesignReviewOptions(design=str(design), reviewers=["claude-opus", "codex"]),
            self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok, run_id="drmi01",
        )
        run_dir = Path(res["run_dir"])
        wf = self.make_workflow(run_dir)

        # Before start_reviewers
        before = wf.reviews()
        self.assertEqual(before["reviews"], {})
        self.assertEqual(before["missing"], ["claude-opus", "codex"])

        wf.start_reviewers()
        (run_dir / "reviews" / "claude-opus.md").write_text(VALID_DESIGN_REVIEW, encoding="utf-8")
        self.herdr.agent_status["drmi01-claude-opus"] = ["done"]
        wf.fail("drmi01-codex", "blocked on MCP")
        wf.wait()
        wf.collect()

        after = wf.reviews()
        self.assertEqual(list(after["reviews"].keys()), ["claude-opus"])
        self.assertEqual(after["missing"], ["codex"])

    def test_prepare_supports_agy_and_opencode_profiles(self):
        raw = {
            "profiles": {
                **RAW["profiles"],
                "agy-rv": {"kind": "agy", "args": ["--mode", "auto"]},
                "mimo": {"kind": "opencode", "args": [], "env": {"OPENCODE_CONFIG_CONTENT": '{"model": "m"}'}},
            },
            "presets": {"default": {"reviewers": ["agy-rv", "mimo"], "orchestrator": "claude-opus", "fixer": "codex"}},
            "settings": {"checkin_sec": 7},
        }
        cfg = parse_config(raw, {})
        cfg.settings.runs_dir = self.root / "runs"
        design = self.repo / "design.md"
        design.write_text("# Design\n", encoding="utf-8")

        res = prepare_design_review(
            DesignReviewOptions(design=str(design)),
            cfg, self.herdr, {**ENV, "HOME": str(self.root)}, self.repo, self.runner, which=which_ok, run_id="drha01",
        )
        run_dir = Path(res["run_dir"])
        # agy session settings written with orchestrator=False (no orchestrator_rules)
        agy_settings = json.loads(agy.settings_path(run_dir, "drha01-agy-rv").read_text(encoding="utf-8"))
        self.assertNotIn("permissions", agy_settings)
        self.assertIn(str(self.repo), agy_settings["trustedWorkspaces"])
        # agy reviewer prompt includes Antigravity CLI block without git add/commit
        agy_prompt = (run_dir / "prompts" / "agy-rv.md").read_text(encoding="utf-8")
        self.assertIn("## Antigravity CLI", agy_prompt)
        self.assertNotIn("`git add`", agy_prompt.split("## Antigravity CLI")[1])
        # opencode.json written in non-interactive mode (question denied)
        oc = json.loads((run_dir / OPENCODE_CONFIG_NAME).read_text(encoding="utf-8"))
        self.assertEqual(oc, opencode_config(run_dir, interactive=False))

    def test_prepare_preset_plan_only_and_inline_notes_plus_post_finish_close(self):
        plan = self.repo / "plan.md"
        plan.write_text("# Plan Only\n", encoding="utf-8")

        res = prepare_design_review(
            DesignReviewOptions(preset="quick", plan=str(plan), notes="Focus on task ordering"),
            self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok, run_id="drpl01",
        )
        run_dir = Path(res["run_dir"])
        self.assertEqual(res["reviewers"], ["codex"])
        prompt_text = (run_dir / "prompts" / "codex.md").read_text(encoding="utf-8")
        self.assertIn("**Design document / draft:** (not provided)", prompt_text)
        self.assertIn(f"**Implementation plan:** {plan.resolve()}", prompt_text)
        self.assertIn("**Reviewer notes / focus:** Focus on task ordering", prompt_text)

        wf = self.make_workflow(run_dir)
        wf.start_reviewers()
        wf.finish()
        # With close_agents_on_finish=False, tab stays open until explicit close()
        self.assertEqual(self.herdr.calls_named("tab_close"), [])
        closed = wf.close(force=False, environ=ENV)
        self.assertEqual(len(closed["closed"]), 1)
        self.assertEqual(closed["failed"], {})

    def test_unborn_head_git_repo_prepare_start_collect_finish(self):
        unborn = self.root / "fresh-repo"
        unborn.mkdir()
        git(unborn, "init", "-q", "-b", "main")
        design = unborn / "design.md"
        design.write_text("# Fresh Repo Design\n", encoding="utf-8")

        res = prepare_design_review(
            DesignReviewOptions(design=str(design), reviewers=["codex"]),
            self.cfg, self.herdr, ENV, unborn, self.runner, which=which_ok, run_id="drub01",
        )
        run_dir = Path(res["run_dir"])
        run_meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertTrue(run_meta["is_git"])
        self.assertFalse(run_meta["has_head"])
        self.assertEqual(run_meta["branch"], "main")
        self.assertEqual(run_meta["uncommitted"], ["?? design.md"])

        wf = self.make_workflow(run_dir)
        wf.start_reviewers()
        st = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertTrue(st["tree_hash_before"])

        # Modifying the uncommitted draft between start and collect triggers drift detection.
        design.write_text("# Rewritten Fresh Repo Design\n", encoding="utf-8")
        (run_dir / "reviews" / "codex.md").write_text(VALID_DESIGN_REVIEW, encoding="utf-8")
        self.herdr.agent_status["drub01-codex"] = ["done"]
        wf.wait()
        col = wf.collect()
        self.assertEqual(col["collected"], ["drub01-codex"])
        self.assertTrue(col["drift"])
        self.assertTrue(col["drift_status"])

        fin = wf.finish()
        self.assertEqual(fin["phase"], "finished")
        self.assertEqual(fin["reviews"], 1)

    def test_hints_quote_runner_path_only_when_needed(self):
        design = self.repo / "design.md"
        design.write_text("# Design\n", encoding="utf-8")

        safe = prepare_design_review(
            DesignReviewOptions(design=str(design), reviewers=["codex"]),
            self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok, run_id="drhs01",
        )
        self.assertEqual(safe["hints"]["start"], f"{self.runner} run start-reviewers --run {safe['run_dir']}")
        self.assertEqual(safe["hints"]["caller"], f"{self.runner} run caller --run {safe['run_dir']}")
        self.assertEqual(safe["hints"]["status"], f"{self.runner} status --kind design-review")
        self.assertEqual(safe["hints"]["close"], f"{self.runner} close --kind design-review")

        spaced = self.root / "my plugin" / "herdr-review"
        spaced.parent.mkdir()
        spaced.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        res = prepare_design_review(
            DesignReviewOptions(design=str(design), reviewers=["codex"]),
            self.cfg, FakeHerdr(), ENV, self.repo, spaced, which=which_ok, run_id="drhs02",
        )
        self.assertEqual(res["hints"]["start"], f"'{spaced}' run start-reviewers --run {res['run_dir']}")
        self.assertEqual(res["hints"]["caller"], f"'{spaced}' run caller --run {res['run_dir']}")
        self.assertEqual(res["hints"]["status"], f"'{spaced}' status --kind design-review")
        self.assertEqual(res["hints"]["close"], f"'{spaced}' close --kind design-review")

    def test_design_review_single_vs_multi_reviewer_tab_labels(self):
        design = self.repo / "2026-12-15-tab-names-design.md"
        design.write_text("# Tab Names Design\n", encoding="utf-8")

        # 1 usable reviewer (second skipped as ghost) -> single-model label "dr: tab-names"
        herdr1 = FakeHerdr()
        res1 = prepare_design_review(
            DesignReviewOptions(design=str(design), reviewers=["codex", "ghost"]),
            self.cfg, herdr1, ENV, self.repo, self.runner, which=which_ok, run_id="drsm01",
        )
        run_dir1 = Path(res1["run_dir"])
        self.assertEqual(res1["tab_title"], "tab-names")
        self.assertEqual(json.loads((run_dir1 / "run.json").read_text(encoding="utf-8"))["tab_title"], "tab-names")
        self.assertEqual(json.loads((run_dir1 / "status.json").read_text(encoding="utf-8"))["tab_title"], "tab-names")

        wf1 = self.make_workflow(run_dir1, herdr=herdr1)
        wf1.start_reviewers()
        self.assertEqual([c[3] for c in herdr1.calls_named("tab_create")], ["dr: tab-names"])
        self.assertEqual(herdr1.tab_labels["w1:t2"], "dr: tab-names ⏳")
        st1 = json.loads((run_dir1 / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st1["agents"]["drsm01-codex"]["tab_label"], "dr: tab-names")
        self.assertEqual(st1["agents"]["drsm01-codex"]["terminal_id"], "term_fake_2")
        wf1.finish()
        self.assertEqual(
            herdr1.calls_named("notification_show")[-1],
            ("notification_show", "herdr-review: дизайн-ревью готово", "tab-names: отзывов 0", "done"),
        )

        # 2 usable reviewers with explicit title -> multi-model labels "dr auth-retry: claude-opus", "dr auth-retry: codex"
        herdr2 = FakeHerdr()
        res2 = prepare_design_review(
            DesignReviewOptions(design=str(design), reviewers=["claude-opus", "codex"], title="auth-retry"),
            self.cfg, herdr2, ENV, self.repo, self.runner, which=which_ok, run_id="drsm02",
        )
        run_dir2 = Path(res2["run_dir"])
        self.assertEqual(res2["tab_title"], "auth-retry")
        wf2 = self.make_workflow(run_dir2, herdr=herdr2)
        wf2.start_reviewers()
        self.assertEqual(
            [c[3] for c in herdr2.calls_named("tab_create")],
            ["dr auth-retry: claude-opus", "dr auth-retry: codex"],
        )
        self.assertEqual(herdr2.tab_labels["w1:t2"], "dr auth-retry: claude-opus ⏳")
        self.assertEqual(herdr2.tab_labels["w1:t3"], "dr auth-retry: codex ⏳")
        st2 = json.loads((run_dir2 / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st2["agents"]["drsm02-claude-opus"]["tab_label"], "dr auth-retry: claude-opus")
        self.assertEqual(st2["agents"]["drsm02-claude-opus"]["terminal_id"], "term_fake_2")
        self.assertEqual(st2["agents"]["drsm02-codex"]["tab_label"], "dr auth-retry: codex")
        self.assertEqual(st2["agents"]["drsm02-codex"]["terminal_id"], "term_fake_3")
        wf2.finish()
        self.assertEqual(
            herdr2.calls_named("notification_show")[-1],
            ("notification_show", "herdr-review: дизайн-ревью готово", "auth-retry: отзывов 0", "done"),
        )

    def test_agy_design_reviewer_waits_for_sensor_and_verifies_prompt(self):
        raw = {
            "profiles": {
                **RAW["profiles"],
                "agy-rv": {"kind": "agy", "args": ["--mode", "auto"]},
            },
            "presets": {"default": {"reviewers": ["agy-rv"], "orchestrator": "claude-opus", "fixer": "codex"}},
            "settings": {"checkin_sec": 7},
        }
        cfg = parse_config(raw, {})
        cfg.settings.runs_dir = self.root / "runs"
        design = self.repo / "design.md"
        design.write_text("# Design\n", encoding="utf-8")
        herdr = FakeHerdr()

        res = prepare_design_review(
            DesignReviewOptions(design=str(design), reviewers=["agy-rv"]),
            cfg, herdr, {**ENV, "HOME": str(self.root)}, self.repo, self.runner, which=which_ok, run_id="drag01",
        )
        run_dir = Path(res["run_dir"])
        agent = "drag01-agy-rv"
        state_file = agy.state_path(run_dir, agent)
        herdr.screens[agent] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        orig_prompt = herdr.agent_prompt
        attempts = {"n": 0}

        def on_sleep(t: float) -> None:
            if t == 1.0:
                state_file.write_text(json.dumps({"agent_state": "idle", "context_window": 1000000, "seq": 1}), encoding="utf-8")

        def prompt_false_then_working(name, text, until=None, timeout_ms=None):
            if name == agent:
                attempts["n"] += 1
                if attempts["n"] == 2:
                    state_file.write_text(json.dumps({"agent_state": "working", "context_window": 1000000, "seq": 2}), encoding="utf-8")
            return orig_prompt(name, text, until=until, timeout_ms=timeout_ms)

        herdr.agent_prompt = prompt_false_then_working
        clock = FakeClock(on_sleep=on_sleep)
        with mock.patch("herdr_review.pool.load_config", return_value=cfg):
            wf = DesignReviewWorkflow(run_dir, herdr=herdr, poll_sec=0, clock=clock, sleep=clock.sleep)
            started = wf.start_reviewers()
        self.assertEqual(started["agents"][agent]["state"], "working")
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 2)
        self.assertEqual(clock.t, 16.0)


if __name__ == "__main__":
    unittest.main()
