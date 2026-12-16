import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from herdr_review import __version__, exclusive, gitutil
from herdr_review.cli import build_parser, main, resolve_any_report_run, resolve_status_run_dir, scope_lines, status_run_spec
from herdr_review.herdr import HerdrResult
from herdr_review.launch import basename_slug, project_slug
from herdr_review.runner import RunnerError
from herdr_review.status import RunStatus
from tests.unit.test_exclusive import Held, iso_ago, make_run_dir


class CliSmokeTest(unittest.TestCase):
    def test_version_flag_prints_version(self):
        out = io.StringIO()
        with redirect_stdout(out):
            with self.assertRaises(SystemExit) as ctx:
                main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), f"herdr-review {__version__}")


class CliParsingTest(unittest.TestCase):
    def test_launch_flags(self):
        args = build_parser().parse_args(["launch", "--reviewers", "a,b", "--no-autodecide", "--layout", "grid", "--json"])
        self.assertEqual(args.reviewers, "a,b")
        self.assertIs(args.autodecide, False)
        self.assertEqual(args.layout, "grid")
        args = build_parser().parse_args(["launch"])
        self.assertIsNone(args.autodecide)

    def test_run_subcommands_parse(self):
        args = build_parser().parse_args(["run", "prompt", "hr1-codex", "--file", "/x", "--retry", "--run", "/r"])
        self.assertEqual((args.subcmd, args.name, args.file, args.retry, args.run), ("prompt", "hr1-codex", "/x", True, "/r"))
        args = build_parser().parse_args(["run", "finish", "--commits", "a,b"])
        self.assertEqual(args.commits, "a,b")
        args = build_parser().parse_args(["run", "notify", "--title", "t", "--sound", "request"])
        self.assertEqual(args.sound, "request")

    def test_run_autodecide_parses(self):
        args = build_parser().parse_args(["run", "autodecide", "--run", "/r"])
        self.assertEqual((args.subcmd, args.run), ("autodecide", "/r"))

    def test_status_prints_the_decision_mode(self):
        with tempfile.TemporaryDirectory() as d:
            run_dir = Path(d)
            st = RunStatus.create(run_dir, run_id="hrtest", repo=d, layout="tabs")
            st.set("autodecide", False)
            st.save()
            out = io.StringIO()
            with redirect_stdout(out):
                main(["status", "--run", str(run_dir)])
            self.assertIn("autodecide: off", out.getvalue())
            st.set("autodecide", True)
            st.set("autodecide_switched_at", "2026-09-10T16:33:00+00:00")
            st.save()
            out = io.StringIO()
            with redirect_stdout(out):
                main(["status", "--run", str(run_dir)])
            self.assertIn("autodecide: on", out.getvalue())
            self.assertIn("2026-09-10T16:33:00+00:00", out.getvalue())

    def test_status_names_an_agents_background_work_in_place_of_its_reason(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunStatus.create(Path(d), run_id="hrtest", repo=d, layout="tabs")
            st.add_agent("hrtest-grok", role="reviewer", profile="grok", kind="grok", state="working",
                         reason="an older reason", background="grok: 1 command still running")
            st.add_agent("hrtest-codex", role="reviewer", profile="codex", kind="codex", state="working", reason="its reason")
            out = io.StringIO()
            with redirect_stdout(out):
                main(["status", "--run", d])
            lines = out.getvalue().splitlines()
            self.assertTrue(next(l for l in lines if l.startswith("hrtest-grok")).endswith("фон: grok: 1 command still running"))
            self.assertTrue(next(l for l in lines if l.startswith("hrtest-codex")).endswith("its reason"))

    def test_status_shows_the_reason_of_an_agent_that_is_not_working(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunStatus.create(Path(d), run_id="hrtest", repo=d, layout="tabs")
            st.add_agent("hrtest-grok", role="reviewer", profile="grok", kind="grok", state="failed",
                         reason="the user took it off", background="grok: 1 command still running")
            out = io.StringIO()
            with redirect_stdout(out):
                main(["status", "--run", d])
            row = next(l for l in out.getvalue().splitlines() if l.startswith("hrtest-grok"))
            self.assertTrue(row.endswith("the user took it off"), row)

    def test_status_says_the_working_tree_changed_not_who_changed_it(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunStatus.create(Path(d), run_id="hrtest", repo=d, layout="tabs")
            st.set("drift", True)
            st.save()
            out = io.StringIO()
            with redirect_stdout(out):
                main(["status", "--run", d])
            self.assertIn("drift: рабочее дерево изменилось во время ревью", out.getvalue())
            self.assertNotIn("ревьюер", out.getvalue())

    def test_status_accepts_positional_latest_and_run_flag(self):
        p = build_parser()
        self.assertEqual(status_run_spec(p.parse_args(["status", "latest"])), "latest")
        self.assertEqual(status_run_spec(p.parse_args(["status", "--run", "latest"])), "latest")
        self.assertEqual(status_run_spec(p.parse_args(["status", "--run", "/some/run"])), "/some/run")
        self.assertEqual(status_run_spec(p.parse_args(["status", "/some/run"])), "/some/run")
        self.assertIsNone(status_run_spec(p.parse_args(["status"])))
        self.assertEqual(status_run_spec(p.parse_args(["status", "latest", "--json"])), "latest")
        agreeing = p.parse_args(["status", "latest", "--run", "latest"])
        self.assertEqual(status_run_spec(agreeing), "latest")
        conflicting = p.parse_args(["status", "latest", "--run", "/flag"])
        with self.assertRaises(RunnerError):
            status_run_spec(conflicting)

    def test_resolve_status_run_dir(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(resolve_status_run_dir("/some/run", {}, Path(d)), Path("/some/run"))
            self.assertEqual(resolve_status_run_dir(None, {"HERDR_REVIEW_RUN": "/env/run"}, Path(d)), Path("/env/run"))
            with self.assertRaises(RunnerError):
                resolve_status_run_dir("latest", {"HERDR_REVIEW_CONFIG": "/nonexistent"}, Path(d))

    def test_bad_poll_sec_is_runner_error(self):
        from herdr_review.cli import cmd_run
        args = build_parser().parse_args(["run", "wait", "--run", "/nope"])
        with self.assertRaises(RunnerError) as ctx:
            cmd_run(args, {"HERDR_REVIEW_POLL_SEC": "fast"})
        self.assertIn("HERDR_REVIEW_POLL_SEC", str(ctx.exception))

    def test_non_positive_poll_sec_is_runner_error(self):
        from herdr_review.cli import cmd_run
        args = build_parser().parse_args(["run", "wait", "--run", "/nope"])
        for raw in ("0", "-1", "nan"):
            with self.assertRaises(RunnerError) as ctx:
                cmd_run(args, {"HERDR_REVIEW_POLL_SEC": raw})
            self.assertIn("must be a positive number", str(ctx.exception))

    def test_launch_scope_flag(self):
        self.assertEqual(build_parser().parse_args(["launch", "--scope", "worktree"]).scope, "worktree")
        self.assertIsNone(build_parser().parse_args(["launch"]).scope)
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                build_parser().parse_args(["launch", "--scope", "everything"])

    def test_scope_lines(self):
        commits = {"scope": "commits", "base": "origin/master", "uncommitted": [" M a.txt", "?? notes/", "?? x"], "untracked": None}
        self.assertEqual(scope_lines(commits), [
            "  объём:        коммиты ветки (origin/master..HEAD)",
            "  вне ревью:    ваши незакоммиченные файлы (изменённых: 1, неотслеживаемых: 2); их никто не удалит и не закоммитит",
        ])
        self.assertEqual(scope_lines({**commits, "uncommitted": []}), ["  объём:        коммиты ветки (origin/master..HEAD)"])
        worktree = {"scope": "worktree", "base": "master", "uncommitted": ["?? new.py"], "untracked": {"files": 3, "skipped": 1}}
        self.assertEqual(scope_lines(worktree), [
            "  объём:        рабочее дерево — коммиты и незакоммиченное; неотслеживаемых файлов у ревьюеров: 3, из них пропущено: 1",
            "  фиксы:        останутся незакоммиченными — закоммитите их сами",
        ])
        self.assertEqual(scope_lines({**worktree, "uncommitted": [" M a.txt"], "untracked": {"files": 0, "skipped": 0}}), [
            "  объём:        рабочее дерево — коммиты и незакоммиченное",
            "  фиксы:        останутся незакоммиченными — закоммитите их сами",
        ])

    def test_close_parses(self):
        args = build_parser().parse_args(["close", "latest", "--force", "--json"])
        self.assertEqual((args.cmd, status_run_spec(args), args.force, args.json), ("close", "latest", True, True))
        args = build_parser().parse_args(["close"])
        self.assertEqual((status_run_spec(args), args.force), (None, False))

    def test_exclusive_parses(self):
        args = build_parser().parse_args(["exclusive", "--wait", "5", "--", "git", "commit", "--", "f"])
        self.assertEqual((args.cmd, args.wait, args.command), ("exclusive", 5.0, ["--", "git", "commit", "--", "f"]))

    def test_exclusive_timeout_parses(self):
        self.assertEqual(build_parser().parse_args(["exclusive", "--", "true"]).timeout, 1800.0)
        self.assertEqual(build_parser().parse_args(["exclusive", "--timeout", "90", "--", "true"]).timeout, 90.0)


class ResolveLatestTest(unittest.TestCase):
    """`latest` is per repository, and two checkouts named the same must not share it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.runs = self.root / "runs"
        config = self.root / "config.yaml"
        config.write_text(
            "profiles:\n  codex: {kind: codex}\n"
            "presets:\n  default: {reviewers: [codex], orchestrator: codex, fixer: codex}\n"
            f"settings: {{runs_dir: {self.runs}}}\n",
            encoding="utf-8",
        )
        self.environ = {"HERDR_REVIEW_CONFIG": str(config)}

    def tearDown(self):
        self.tmp.cleanup()

    def checkout(self, client: str) -> Path:
        repo = self.root / client / "app"
        repo.mkdir(parents=True)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
        return gitutil.repo_root(repo)

    def run_of(self, project: str, repo: Path) -> Path:
        run_dir = self.runs / project / "20260910-120000-hrtest"
        run_dir.mkdir(parents=True)
        (run_dir / "status.json").write_text(json.dumps({"agents": {}, "repo": str(repo)}), encoding="utf-8")
        latest = self.runs / project / "latest"
        latest.symlink_to(run_dir.name)
        return run_dir.resolve()

    def test_latest_does_not_return_another_checkout_with_the_same_name(self):
        one, two = self.checkout("client-one"), self.checkout("client-two")
        run_two = self.run_of(project_slug(two), two)
        self.assertEqual(resolve_status_run_dir("latest", self.environ, two), run_two)
        with self.assertRaises(RunnerError) as ctx:
            resolve_status_run_dir("latest", self.environ, one)
        self.assertIn("no runs", str(ctx.exception))

    def test_a_run_under_the_bare_basename_is_still_found(self):
        one = self.checkout("client-one")
        run = self.run_of(basename_slug(one), one)          # the naming used before the digest
        self.assertEqual(resolve_status_run_dir("latest", self.environ, one), run)

    def test_a_bare_basename_run_of_another_repository_is_not_used(self):
        one, two = self.checkout("client-one"), self.checkout("client-two")
        self.run_of(basename_slug(one), two)
        with self.assertRaises(RunnerError) as ctx:
            resolve_status_run_dir("latest", self.environ, one)
        self.assertIn("no runs", str(ctx.exception))

    def test_latest_pointing_at_another_repository_is_refused(self):
        one, two = self.checkout("client-one"), self.checkout("client-two")
        self.run_of(project_slug(one), two)                 # the directory was moved or reused
        with self.assertRaises(RunnerError) as ctx:
            resolve_status_run_dir("latest", self.environ, one)
        self.assertIn("points at a run of", str(ctx.exception))
        self.assertIn(str(two), str(ctx.exception))


class StatusQueueTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.runs = self.root / "runs"
        self.run_dir = make_run_dir(self.runs)
        RunStatus.create(self.run_dir, run_id="hrtest", repo=str(self.root), layout="tabs")

    def status(self, *flags: str) -> str:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["status", "--run", str(self.run_dir), *flags]), 0)
        return out.getvalue()

    def hold(self, **holder) -> Held:
        held = Held(self.runs, **holder)
        self.addCleanup(held.release)
        return held

    def test_a_held_queue_names_the_agent_its_run_and_the_command(self):
        self.hold(pid=42, agent="hrtest-codex", run_id="hrtest", command="mvn test", started_at=iso_ago(185))
        self.assertIn("очередь сборок: занята — hrtest-codex (прогон hrtest): mvn test, 3 мин", self.status())
        queue = json.loads(self.status("--json"))["exclusive"]
        self.assertEqual({k: queue[k] for k in ("held", "agent", "run_id", "pid", "command")},
                         {"held": True, "agent": "hrtest-codex", "run_id": "hrtest", "pid": 42, "command": "mvn test"})

    def test_a_holder_outside_a_review(self):
        self.hold(pid=42, agent=None, run_id=None, command="make", started_at=iso_ago(5))
        self.assertRegex(self.status(), r"очередь сборок: занята — pid 42 вне ревью: make, [5-9] с")

    def test_a_free_queue(self):
        self.assertIn("очередь сборок: свободна", self.status())
        self.assertEqual(json.loads(self.status("--json"))["exclusive"], {"held": False})

    def test_a_holder_file_left_by_a_dead_wrapper_is_not_believed(self):
        self.hold(pid=42, agent="hrtest-codex", run_id="hrtest", command="mvn test", started_at=iso_ago(5)).release()
        self.assertIn("очередь сборок: свободна", self.status())

    def test_a_held_queue_without_a_holder_file(self):   # Review Focus 3
        self.hold()
        self.assertIn("очередь сборок: занята — процессом, который себя не назвал", self.status())

    @unittest.skipIf(os.geteuid() == 0, "root reads a file whatever its mode")
    def test_a_queue_file_it_cannot_read(self):
        self.hold().release()
        (self.runs / "exclusive.lock").chmod(0)
        self.assertIn("очередь сборок: не удалось проверить (", self.status())
        self.assertIsNone(json.loads(self.status("--json"))["exclusive"]["held"])


class CloseQueueStopTest(unittest.TestCase):
    """close's line on the command of its run that it stopped in the build queue."""

    def stop(self, lets_go_after: float) -> str | None:
        """What stop_holder reports on hrtest-codex's `mvn test`, whose wrapper lets the queue go <lets_go_after>
        seconds after SIGTERM."""
        held = {"held": True, "agent": "hrtest-codex", "run_id": "hrtest", "pid": 99999, "command": "mvn test", "since_sec": 5}
        now = [0.0]

        def queue_state(runs_dir: Path) -> dict:
            return held if now[0] < lets_go_after else {"held": False}

        with mock.patch("herdr_review.exclusive.queue_state", side_effect=queue_state), \
                mock.patch("herdr_review.exclusive.is_wrapper", return_value=True), mock.patch("herdr_review.exclusive.os.kill"):
            return exclusive.stop_holder(Path("/nowhere"), "hrtest", clock=lambda: now[0],
                                         sleep=lambda s: now.__setitem__(0, now[0] + s))

    def close(self, stopped: str | None, *flags: str, late: str | None = None) -> str:
        result = {"closed": [], "already_closed": [], "left_open": [], "failed": {}, "exclusive_stopped": stopped}
        if late is not None:
            result["exclusive_stopped_while_closing"] = late
        out = io.StringIO()
        with mock.patch("herdr_review.cli.Runner") as runner, redirect_stdout(out):
            runner.return_value.close.return_value = result
            self.assertEqual(main(["close", "/nowhere/run", *flags]), 0)
        return out.getvalue()

    def test_a_command_that_stopped(self):
        self.assertIn("остановлена команда из очереди сборок: hrtest-codex: mvn test\n", self.close(self.stop(1)))

    def test_a_command_still_running_after_the_wait(self):
        text = self.close(self.stop(60))
        self.assertIn("команда из очереди сборок не остановилась за 15 с после SIGTERM: hrtest-codex: mvn test; "
                      "её остановит --timeout\n", text)
        self.assertNotIn("still running", text)

    def test_the_json_keeps_its_value(self):
        self.assertEqual(json.loads(self.close(self.stop(60), "--json"))["exclusive_stopped"],
                         "hrtest-codex: mvn test (still running after 15s)")

    def test_a_stop_while_the_tabs_closed_follows_the_first_one(self):
        text = self.close(self.stop(1), late=exclusive.Stopped("hrtest-fixer: go test ./...", 15))
        first = "остановлена команда из очереди сборок: hrtest-codex: mvn test\n"
        second = ("команда из очереди сборок не остановилась за 15 с после SIGTERM: hrtest-fixer: go test ./...; "
                  "её остановит --timeout\n")
        self.assertIn(first, text)
        self.assertIn(second, text)
        self.assertLess(text.index(first), text.index(second))


class MultiKindCliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.runs = self.root / "runs"
        self.config = self.root / "config.yaml"
        self.config.write_text(
            "profiles:\n  codex: {kind: codex}\n"
            "presets:\n  default: {reviewers: [codex], orchestrator: codex, fixer: codex}\n"
            f"settings: {{runs_dir: {self.runs}}}\n",
            encoding="utf-8",
        )
        self.base_env = {
            "HERDR_REVIEW_CONFIG": str(self.config),
            "HERDR_SESSION": "sess-1",
            "HERDR_SOCKET_PATH": "/tmp/herdr-test.sock",
        }

    def _make_git_repo(self, name: str = "app") -> Path:
        repo = self.root / name
        repo.mkdir(parents=True)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
        return gitutil.repo_root(repo)

    def _make_run(
        self,
        project: str,
        dirname: str,
        *,
        run_kind: str,
        repo: Path,
        phase: str = "finished",
        symlink_name: str | None = None,
        extra_run: dict | None = None,
        extra_status: dict | None = None,
    ) -> Path:
        run_dir = self.runs / project / dirname
        run_dir.mkdir(parents=True, exist_ok=True)
        run_json = {
            "run_kind": run_kind,
            "run_id": dirname.split("-")[-1],
            "repo": str(repo),
            "layout": "tabs",
            "herdr_session": "sess-1",
            "herdr_socket_path": "/tmp/herdr-test.sock",
            "reviewers": [],
            **(extra_run or {}),
        }
        (run_dir / "run.json").write_text(json.dumps(run_json), encoding="utf-8")
        st = RunStatus.create(
            run_dir,
            run_id=run_json["run_id"],
            run_kind=run_kind,
            repo=str(repo),
            layout="tabs",
            phase=phase,
            **(extra_status or {}),
        )
        st.save()
        if symlink_name:
            link = self.runs / project / symlink_name
            link.unlink(missing_ok=True)
            link.symlink_to(run_dir.name)
        return run_dir.resolve()

    def test_design_review_and_delegate_flags_parse(self):
        p = build_parser()

        args = p.parse_args([
            "design-review", "--preset", "fast", "--reviewers", "a,b",
            "--design", "d.md", "--plan", "p.md", "--draft-file", "dr.md",
            "--context-file", "c.md", "--notes", "focus", "--autodecide", "--json",
        ])
        self.assertEqual(args.cmd, "design-review")
        self.assertEqual((args.preset, args.reviewers, args.design, args.plan, args.draft_file, args.context_file),
                         ("fast", "a,b", "d.md", "p.md", "dr.md", "c.md"))
        self.assertEqual(args.notes, "focus")
        self.assertIsNone(args.notes_file)
        self.assertIs(args.autodecide, True)
        self.assertIs(args.json, True)

        args = p.parse_args(["design-review", "--design", "d.md", "--notes-file", "n.md", "--no-autodecide"])
        self.assertEqual(args.notes_file, "n.md")
        self.assertIsNone(args.notes)
        self.assertIs(args.autodecide, False)

        args = p.parse_args([
            "delegate", "--profile", "codex", "--mode", "subagent", "--plan", "p.md",
            "--design", "d.md", "--context-file", "c.md", "--instructions", "do it", "--focus", "--json",
        ])
        self.assertEqual(args.cmd, "delegate")
        self.assertEqual((args.profile, args.mode, args.plan, args.design, args.context_file, args.instructions),
                         ("codex", "subagent", "p.md", "d.md", "c.md", "do it"))
        self.assertIs(args.focus, True)
        self.assertIs(args.json, True)

        args = p.parse_args(["delegate", "--profile", "codex", "--mode", "native", "--plan", "p.md", "--instructions-file", "i.md"])
        self.assertEqual((args.mode, args.instructions_file), ("native", "i.md"))

        # Mutual exclusion checks
        for bad in (
            ["design-review", "--notes", "a", "--notes-file", "b"],
            ["design-review", "--autodecide", "--no-autodecide"],
            ["delegate", "--profile", "codex", "--mode", "subagent", "--plan", "p.md",
             "--instructions", "a", "--instructions-file", "b"],
            ["delegate", "--profile", "codex", "--mode", "bogus", "--plan", "p.md"],
        ):
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    p.parse_args(bad)

        # run wait --checkin validation (seconds(zero_ok=False))
        self.assertEqual(p.parse_args(["run", "wait", "--checkin", "90"]).checkin, 90.0)
        self.assertIsNone(p.parse_args(["run", "wait"]).checkin)
        for bad_checkin in ("0", "-1", "nan", "inf", "abc"):
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    p.parse_args(["run", "wait", "--checkin", bad_checkin])

        # run reviews, run caller, run finish --report-file
        self.assertEqual(p.parse_args(["run", "reviews", "--run", "/r"]).subcmd, "reviews")
        self.assertEqual(p.parse_args(["run", "caller", "--run", "/r"]).subcmd, "caller")
        self.assertEqual(p.parse_args(["run", "finish", "--report-file", "/tmp/rep.md"]).report_file, "/tmp/rep.md")

        # --kind choices on status and close
        for cmd in ("status", "close"):
            for kind in ("review", "design-review", "delegate"):
                self.assertEqual(p.parse_args([cmd, "--kind", kind]).kind, kind)
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    p.parse_args([cmd, "--kind", "unknown"])

    def test_resolve_status_run_dir_with_kind_and_herdr_review_run_precedence(self):
        repo = self._make_git_repo("myrepo")
        slug = project_slug(repo)
        review_dir = self._make_run(slug, "20261203-100000-hr0001", run_kind="review", repo=repo, symlink_name="latest")
        design_dir = self._make_run(slug, "20261203-100001-dr0001", run_kind="design-review", repo=repo, symlink_name="latest-design-review")
        delegate_dir = self._make_run(slug, "20261203-100002-dl0001", run_kind="delegate", repo=repo, symlink_name="latest-delegate")

        # --kind review ignores HERDR_REVIEW_RUN pointing at a delegate run and resolves latest
        env_with_delegate = {**self.base_env, "HERDR_REVIEW_RUN": str(delegate_dir)}
        self.assertEqual(resolve_status_run_dir(None, env_with_delegate, repo, kind="review"), review_dir)
        # --kind delegate matches HERDR_REVIEW_RUN pointing at a delegate run
        self.assertEqual(resolve_status_run_dir(None, env_with_delegate, repo, kind="delegate"), delegate_dir)
        # without --kind, HERDR_REVIEW_RUN wins
        self.assertEqual(resolve_status_run_dir(None, env_with_delegate, repo), delegate_dir)

        # --kind design-review resolves latest-design-review; --kind delegate resolves latest-delegate
        self.assertEqual(resolve_status_run_dir(None, self.base_env, repo, kind="design-review"), design_dir)
        self.assertEqual(resolve_status_run_dir(None, self.base_env, repo, kind="delegate"), delegate_dir)
        self.assertEqual(resolve_status_run_dir("latest", self.base_env, repo, kind="design-review"), design_dir)
        self.assertEqual(resolve_status_run_dir("latest", self.base_env, repo, kind="delegate"), delegate_dir)

        # Explicit path checked against --kind: matching kind succeeds, mismatching kind raises RunnerError
        self.assertEqual(resolve_status_run_dir(str(delegate_dir), self.base_env, repo, kind="delegate"), delegate_dir)
        self.assertEqual(resolve_status_run_dir(str(design_dir), self.base_env, repo, kind="design-review"), design_dir)
        self.assertEqual(resolve_status_run_dir(str(review_dir), self.base_env, repo, kind="review"), review_dir)
        with self.assertRaisesRegex(RunnerError, f"{delegate_dir} is a delegate run, not review"):
            resolve_status_run_dir(str(delegate_dir), self.base_env, repo, kind="review")
        with self.assertRaisesRegex(RunnerError, f"{design_dir} is a design-review run, not delegate"):
            resolve_status_run_dir(str(design_dir), self.base_env, repo, kind="delegate")

        # `status --kind review <delegate_dir>` and `close --kind review <delegate_dir>` both fail with zero closes
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.base_env, clear=False), redirect_stdout(out), redirect_stderr(err):
            rc = main(["status", "--kind", "review", str(delegate_dir)])
        self.assertEqual(rc, 1)
        self.assertIn(f"{delegate_dir} is a delegate run, not review", err.getvalue())

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.base_env, clear=False), \
                mock.patch("herdr_review.cli.DelegateWorkflow") as mock_wf, \
                mock.patch("herdr_review.herdr.Herdr.tab_close") as mock_tab_close, \
                redirect_stdout(out), redirect_stderr(err):
            rc = main(["close", "--kind", "review", str(delegate_dir)])
        self.assertEqual(rc, 1)
        self.assertIn(f"{delegate_dir} is a delegate run, not review", err.getvalue())
        mock_wf.assert_not_called()
        mock_tab_close.assert_not_called()

        # Non-git directory resolves <runs_dir>/<project_slug(cwd)>/latest-design-review
        nongit = (self.root / "notes-workspace").resolve()
        nongit.mkdir()
        nongit_design = self._make_run(
            project_slug(nongit),
            "20261203-110000-dr0002",
            run_kind="design-review",
            repo=nongit,
            symlink_name="latest-design-review",
            extra_run={"is_git": False, "branch": None},
            extra_status={"is_git": False, "branch": None},
        )
        self.assertEqual(resolve_status_run_dir(None, self.base_env, nongit, kind="design-review"), nongit_design)

    def test_close_refuses_delegate_unless_explicitly_targeted(self):
        repo = self._make_git_repo("delrepo")
        slug = project_slug(repo)
        delegate_dir = self._make_run(
            slug,
            "20261203-100002-dl0001",
            run_kind="delegate",
            repo=repo,
            phase="finished",
            symlink_name="latest-delegate",
            extra_run={"mode": "subagent", "worker": {"name": "dl0001-codex", "profile": "codex", "kind": "codex"}},
            extra_status={"mode": "subagent"},
        )
        st = RunStatus.load(delegate_dir)
        st.add_agent("dl0001-codex", role="delegate", profile="codex", kind="codex", state="done", tab="w1:t2", pane="w1:p2")

        env = {**self.base_env, "HERDR_REVIEW_RUN": str(delegate_dir)}
        close_result = {"closed": ["w1:t2"], "already_closed": [], "left_open": [], "failed": {}}

        # Implicit `close` (bare, empty string, or latest) with HERDR_REVIEW_RUN pointing at delegate run MUST fail
        # with zero tab_close calls.
        for argv in (["close"], ["close", ""], ["close", "--run", ""], ["close", "latest"]):
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.dict(os.environ, env, clear=False), \
                        mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                        mock.patch("herdr_review.cli.DelegateWorkflow") as mock_wf, \
                        mock.patch("herdr_review.herdr.Herdr.tab_close") as mock_tab_close, \
                        redirect_stdout(out), redirect_stderr(err):
                    mock_wf.return_value.close.return_value = close_result
                    rc = main(argv)
                self.assertEqual(rc, 1)
                if argv != ["close", "latest"]:
                    self.assertIn("--kind delegate", err.getvalue())
                    self.assertIn("run directory", err.getvalue())
                mock_wf.assert_not_called()
                mock_tab_close.assert_not_called()

        # Even if a stray `latest` symlink points at the delegate run, `close latest` refuses implicitly.
        (delegate_dir.parent / "latest").symlink_to(delegate_dir.name)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                mock.patch("herdr_review.cli.DelegateWorkflow") as mock_wf, \
                mock.patch("herdr_review.herdr.Herdr.tab_close") as mock_tab_close, \
                redirect_stdout(out), redirect_stderr(err):
            mock_wf.return_value.close.return_value = close_result
            rc = main(["close", "latest"])
        self.assertEqual(rc, 1)
        self.assertIn("--kind delegate", err.getvalue())
        mock_wf.assert_not_called()
        mock_tab_close.assert_not_called()

        # Explicit `--kind delegate` succeeds
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch("herdr_review.cli.DelegateWorkflow") as mock_wf, \
                redirect_stdout(out), redirect_stderr(err):
            mock_wf.return_value.close.return_value = close_result
            rc = main(["close", "--kind", "delegate"])
        self.assertEqual(rc, 0, err.getvalue())
        mock_wf.assert_called_once()
        mock_wf.return_value.close.assert_called_once()

        # Explicit run directory succeeds
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch("herdr_review.cli.DelegateWorkflow") as mock_wf, \
                redirect_stdout(out), redirect_stderr(err):
            mock_wf.return_value.close.return_value = close_result
            rc = main(["close", str(delegate_dir)])
        self.assertEqual(rc, 0, err.getvalue())
        mock_wf.assert_called_once()
        mock_wf.return_value.close.assert_called_once()

    def test_status_text_formatted_per_run_kind_and_live_delegate_overlay(self):
        workdir = (self.root / "proj").resolve()
        workdir.mkdir()
        slug = project_slug(workdir)

        # 1. design-review (non-git: no branch, waiting_for_user=True)
        dr_dir = self._make_run(
            slug,
            "20261203-100001-dr0001",
            run_kind="design-review",
            repo=workdir,
            phase="disputed",
            extra_run={"is_git": False, "branch": None},
            extra_status={"is_git": False, "branch": None, "waiting_for_user": True, "autodecide": False},
        )
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["status", "--run", str(dr_dir)]), 0)
        text = out.getvalue()
        self.assertIn(f"run dr0001 (design-review)  phase: disputed  workdir: {workdir}", text)
        self.assertNotIn("branch:", text)
        self.assertNotIn("None → None", text)
        self.assertIn("ожидает ответа пользователя\n", text)
        self.assertNotIn("в панели оркестратора", text)

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["status", "--run", str(dr_dir), "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["run_kind"], "design-review")

        # 2. delegate (in delegated phase -> read-only live overlay from live_agent_view, never writes status.json)
        dl_dir = self._make_run(
            slug,
            "20261203-100002-dl0001",
            run_kind="delegate",
            repo=workdir,
            phase="delegated",
            extra_run={"is_git": True, "branch": "feat", "mode": "subagent",
                       "worker": {"name": "dl0001-codex", "profile": "codex", "kind": "codex"}},
            extra_status={"is_git": True, "branch": "feat", "mode": "subagent", "waiting_for_user": True},
        )
        st = RunStatus.load(dl_dir)
        st.add_agent("dl0001-codex", role="delegate", profile="codex", kind="codex", state="working", tab="w1:t2", pane="w1:p2")
        before_status_text = (dl_dir / "status.json").read_text(encoding="utf-8")

        live_view = {"state": "blocked", "reason": "agy waits for a confirmation", "background": None}
        out = io.StringIO()
        with mock.patch("herdr_review.cli.DelegateWorkflow") as mock_wf, redirect_stdout(out):
            mock_wf.return_value.live_agent_view.return_value = live_view
            self.assertEqual(main(["status", "--run", str(dl_dir)]), 0)
        text = out.getvalue()
        self.assertIn(f"run dl0001 (delegate: subagent)  phase: delegated  workdir: {workdir}  branch: feat", text)
        self.assertIn("ожидает ответа пользователя во вкладке делегата", text)
        self.assertIn("blocked", text)
        self.assertIn("agy waits for a confirmation", text)
        # Overlay changed state (working -> blocked): text table shows '-' in the 6-char since column
        dl_row = next(l for l in text.splitlines() if l.startswith("dl0001-codex"))
        self.assertIn(f"{'blocked':<15} {'-':>6}  -   ", dl_row)
        # status.json on disk MUST NOT be modified!
        self.assertEqual((dl_dir / "status.json").read_text(encoding="utf-8"), before_status_text)

        # JSON output also gets run_kind and the live overlay (with since_sec: null) without mutating status.json
        out = io.StringIO()
        with mock.patch("herdr_review.cli.DelegateWorkflow") as mock_wf, redirect_stdout(out):
            mock_wf.return_value.live_agent_view.return_value = live_view
            self.assertEqual(main(["status", "--run", str(dl_dir), "--json"]), 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["run_kind"], "delegate")
        self.assertEqual(payload["agents"]["dl0001-codex"]["state"], "blocked")
        self.assertEqual(payload["agents"]["dl0001-codex"]["reason"], "agy waits for a confirmation")
        self.assertIsNone(payload["agents"]["dl0001-codex"]["since_sec"])
        self.assertEqual((dl_dir / "status.json").read_text(encoding="utf-8"), before_status_text)

        # When live overlay keeps the stored state (working -> working), since_sec stays an int / '<N>s'
        same_view = {"state": "working", "reason": None, "background": None}
        out_txt, out_json = io.StringIO(), io.StringIO()
        with mock.patch("herdr_review.cli.DelegateWorkflow") as mock_wf, redirect_stdout(out_txt):
            mock_wf.return_value.live_agent_view.return_value = same_view
            self.assertEqual(main(["status", "--run", str(dl_dir)]), 0)
        same_row = next(l for l in out_txt.getvalue().splitlines() if l.startswith("dl0001-codex"))
        self.assertRegex(same_row, r"working\s+\d+s  -")
        with mock.patch("herdr_review.cli.DelegateWorkflow") as mock_wf, redirect_stdout(out_json):
            mock_wf.return_value.live_agent_view.return_value = same_view
            self.assertEqual(main(["status", "--run", str(dl_dir), "--json"]), 0)
        same_payload = json.loads(out_json.getvalue())
        self.assertIsInstance(same_payload["agents"]["dl0001-codex"]["since_sec"], int)

        # 3. review unchanged
        rv_dir = self._make_run(
            slug,
            "20261203-100003-hr0001",
            run_kind="review",
            repo=workdir,
            phase="disputed",
            extra_run={"branch": "feat", "base": "master"},
            extra_status={"branch": "feat", "base": "master", "waiting_for_user": True, "autodecide": False},
        )
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["status", "--run", str(rv_dir)]), 0)
        text = out.getvalue()
        self.assertIn("run hr0001  phase: disputed  branch: feat → master", text)
        self.assertIn("ожидает ответа пользователя в панели оркестратора", text)

    def test_workflow_for_and_run_dispatch(self):
        from herdr_review.cli import cmd_run, workflow_for
        from herdr_review.delegate import DelegateWorkflow
        from herdr_review.design_review import DesignReviewWorkflow
        from herdr_review.runner import Runner

        workdir = (self.root / "wfproj").resolve()
        workdir.mkdir()
        slug = project_slug(workdir)
        dr_dir = self._make_run(slug, "20261203-120001-dr0001", run_kind="design-review", repo=workdir, phase="reviewing")
        dl_dir = self._make_run(slug, "20261203-120002-dl0001", run_kind="delegate", repo=workdir, phase="delegated")
        rv_dir = self._make_run(slug, "20261203-120003-hr0001", run_kind="review", repo=workdir, phase="reviewing")

        self.assertIsInstance(workflow_for(dr_dir, poll_sec=0.5), DesignReviewWorkflow)
        self.assertIsInstance(workflow_for(dl_dir, poll_sec=0.5), DelegateWorkflow)
        self.assertIsInstance(workflow_for(rv_dir, poll_sec=0.5), Runner)

        # Missing run.json defaults to Runner (preserves mock.patch("herdr_review.cli.Runner"))
        with mock.patch("herdr_review.cli.Runner") as mock_runner:
            workflow_for(Path("/nowhere/missing-run"), poll_sec=1.0)
            mock_runner.assert_called_once_with(Path("/nowhere/missing-run"), poll_sec=1.0)

        # `run reviews` and `run caller` work on design-review and raise RunnerError on review/delegate
        (dr_dir / "caller.md").write_text("# caller\n", encoding="utf-8")
        p = build_parser()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cmd_run(p.parse_args(["run", "caller", "--run", str(dr_dir)]), self.base_env), 0)
        self.assertIn("# caller", json.loads(out.getvalue())["content"])

        for wrong_dir in (rv_dir, dl_dir):
            for subcmd in ("reviews", "caller"):
                with self.assertRaises(RunnerError):
                    cmd_run(p.parse_args(["run", subcmd, "--run", str(wrong_dir)]), self.base_env)

        # `run wait --checkin` forwards checkin_sec
        with mock.patch("herdr_review.cli.workflow_for") as mock_wf_for:
            wf = mock_wf_for.return_value
            wf.run_kind = "design-review"
            wf.run_dir = dr_dir
            wf.wait.return_value = {"reason": "checkin", "agents": {}, "pending": [], "settled": True}
            with redirect_stdout(io.StringIO()):
                cmd_run(p.parse_args(["run", "wait", "--checkin", "42", "--run", str(dr_dir)]), self.base_env)
            wf.wait.assert_called_once_with(agent=None, checkin_sec=42.0)

        # `run finish --report-file` forwards report_file on DesignReviewWorkflow and rejects on Runner/DelegateWorkflow
        with mock.patch.object(DesignReviewWorkflow, "finish", return_value={"phase": "finished", "reviews": 0, "closed": []}) as mock_fin:
            with redirect_stdout(io.StringIO()):
                cmd_run(p.parse_args(["run", "finish", "--report-file", "rep.md", "--run", str(dr_dir)]), self.base_env)
            mock_fin.assert_called_once_with(report_file="rep.md")

        with self.assertRaises(RunnerError):
            cmd_run(p.parse_args(["run", "finish", "--report-file", "rep.md", "--run", str(rv_dir)]), self.base_env)
        with self.assertRaises(RunnerError):
            cmd_run(p.parse_args(["run", "finish", "--report-file", "", "--run", str(rv_dir)]), self.base_env)
        with self.assertRaises(RunnerError):
            cmd_run(p.parse_args(["run", "finish", "--report-file", "rep.md", "--run", str(dl_dir)]), self.base_env)
        with self.assertRaises(RunnerError):
            cmd_run(p.parse_args(["run", "finish", "--report-file", "", "--run", str(dl_dir)]), self.base_env)

        with mock.patch.object(DelegateWorkflow, "finish", return_value={"phase": "finished", "commits": [], "closed": []}) as mock_dl_fin:
            with redirect_stdout(io.StringIO()):
                cmd_run(p.parse_args(["run", "finish", "--run", str(dl_dir)]), self.base_env)
            mock_dl_fin.assert_called_once_with()

        # `run finish --commits` is rejected for design-review and delegate runs
        with self.assertRaisesRegex(RunnerError, "--commits is only supported for code review runs"):
            cmd_run(p.parse_args(["run", "finish", "--commits", "abc123", "--run", str(dr_dir)]), self.base_env)
        with self.assertRaisesRegex(RunnerError, "--commits is only supported for code review runs"):
            cmd_run(p.parse_args(["run", "finish", "--commits", "abc123", "--run", str(dl_dir)]), self.base_env)

    def test_main_catches_design_review_and_delegate_errors(self):
        from herdr_review.delegate import DelegateError
        from herdr_review.design_review import DesignReviewError

        err = io.StringIO()
        with mock.patch.dict(os.environ, self.base_env, clear=False), \
                mock.patch("herdr_review.cli.prepare_design_review", side_effect=DesignReviewError("bad design")), \
                redirect_stderr(err):
            rc = main(["design-review", "--design", "d.md"])
        self.assertEqual(rc, 1)
        self.assertIn("bad design", err.getvalue())

        err = io.StringIO()
        with mock.patch.dict(os.environ, self.base_env, clear=False), \
                mock.patch("herdr_review.cli.launch_delegate", side_effect=DelegateError("bad delegate")), \
                redirect_stderr(err):
            rc = main(["delegate", "--profile", "codex", "--mode", "subagent", "--plan", "p.md"])
        self.assertEqual(rc, 1)
        self.assertIn("bad delegate", err.getvalue())

    def test_design_review_and_delegate_text_output(self):
        dr_result = {
            "run_id": "dr1234",
            "run_dir": "/runs/proj/dr1234",
            "caller_prompt": "/runs/proj/dr1234/caller.md",
            "workdir": "/work/proj",
            "is_git": True,
            "branch": "feat",
            "reviewers": ["codex"],
            "skipped": ["ghost"],
            "docs": {},
            "autodecide": False,
            "layout": "tabs",
            "warnings": ["a warning"],
            "hints": {"start": "hr run start-reviewers", "status": "hr status --kind design-review"},
        }
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.base_env, clear=False), \
                mock.patch("herdr_review.cli.prepare_design_review", return_value=dr_result), \
                redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(["design-review", "--design", "d.md"]), 0)
        self.assertIn("Подготовлено дизайн-ревью dr1234", out.getvalue())
        self.assertIn("пропущены:    ghost", out.getvalue())
        self.assertIn("warning: a warning", err.getvalue())

        dl_result = {
            "run_id": "dl1234",
            "run_dir": "/runs/proj/dl1234",
            "handoff_prompt": "/runs/proj/dl1234/handoff.md",
            "workdir": "/work/proj",
            "is_git": False,
            "branch": None,
            "head": None,
            "agent": "dl1234-codex",
            "profile": "codex",
            "kind": "codex",
            "mode": "native",
            "skill": "superpowers:executing-plans",
            "tab": "w1:t2",
            "pane": "w1:p2",
            "docs": {},
            "warnings": ["another warning"],
            "hints": {
                "focus": "herdr agent focus dl1234-codex",
                "status": "hr status --kind delegate",
                "close": "hr close --kind delegate",
            },
        }
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.base_env, clear=False), \
                mock.patch("herdr_review.cli.launch_delegate", return_value=dl_result), \
                redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(["delegate", "--profile", "codex", "--mode", "native", "--plan", "p.md"]), 0)
        self.assertIn("Запущено делегирование dl1234", out.getvalue())
        self.assertIn("(не git)", out.getvalue())
        self.assertIn("warning: another warning", err.getvalue())

        # Git workspace with branch=None prints `(git)`, not `(не git)`, in both commands
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.base_env, clear=False), \
                mock.patch("herdr_review.cli.prepare_design_review", return_value={**dr_result, "is_git": True, "branch": None}), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["design-review", "--design", "d.md"]), 0)
        self.assertIn("workdir:      /work/proj (git)", out.getvalue())
        self.assertNotIn("(не git)", out.getvalue())

        out = io.StringIO()
        with mock.patch.dict(os.environ, self.base_env, clear=False), \
                mock.patch("herdr_review.cli.launch_delegate", return_value={**dl_result, "is_git": True, "branch": None, "phase": "delegated"}), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["delegate", "--profile", "codex", "--mode", "native", "--plan", "p.md"]), 0)
        self.assertIn("workdir:      /work/proj (git)", out.getvalue())
        self.assertNotIn("(не git)", out.getvalue())
        self.assertNotIn("фаза:", out.getvalue())

        # When delegate already moved out of 'delegated' before launch returned, print the extra phase line
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.base_env, clear=False), \
                mock.patch("herdr_review.cli.launch_delegate", return_value={**dl_result, "phase": "failed"}), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["delegate", "--profile", "codex", "--mode", "native", "--plan", "p.md"]), 0)
        lines = out.getvalue().splitlines()
        mode_idx = next(i for i, l in enumerate(lines) if l.startswith("  режим:"))
        self.assertEqual(lines[mode_idx + 1], "  фаза:         failed (агент уже завершил прогон)")

    def test_status_delegate_read_only_never_writes_runner_log_and_honors_environ(self):
        from herdr_review.cli import cmd_status
        from herdr_review.herdr import HerdrResult
        from tests.unit.test_runner_wait import LiveWrappers, register_wrapper

        workdir = (self.root / "roproj").resolve()
        workdir.mkdir()
        slug = project_slug(workdir)
        dl_dir = self._make_run(
            slug,
            "20261203-100009-dl0009",
            run_kind="delegate",
            repo=workdir,
            phase="delegated",
            extra_run={
                "is_git": False,
                "branch": None,
                "mode": "subagent",
                "herdr_session": "sess-ro",
                "herdr_socket_path": "/tmp/ro.sock",
                "worker": {"name": "dl0009-codex", "profile": "codex", "kind": "codex"},
            },
            extra_status={"is_git": False, "branch": None, "mode": "subagent"},
        )
        st = RunStatus.load(dl_dir)
        st.add_agent("dl0009-codex", role="delegate", profile="codex", kind="codex", state="working", tab="w1:t2", pane="w1:p2")
        status_before = (dl_dir / "status.json").read_bytes()
        log_path = dl_dir / "runner.log"
        self.assertFalse(log_path.exists())

        p = build_parser()
        args = p.parse_args(["status", "--run", str(dl_dir), "--json"])

        # 1) When load_config raises ConfigError, cmd_status must NOT create runner.log or modify status.json.
        broken_env = {
            "HERDR_REVIEW_CONFIG": str(self.root / "missing-config.yaml"),
            "HERDR_SESSION": "sess-ro",
            "HERDR_SOCKET_PATH": "/tmp/ro.sock",
        }
        fake_done = HerdrResult(True, 0, {"agent": {"agent_status": "done"}})
        out = io.StringIO()
        with mock.patch("herdr_review.herdr.Herdr.agent_get", return_value=fake_done), redirect_stdout(out):
            self.assertEqual(cmd_status(args, broken_env), 0)
        self.assertFalse(log_path.exists(), "read-only status must not create runner.log on ConfigError")
        self.assertEqual((dl_dir / "status.json").read_bytes(), status_before)
        self.assertEqual(json.loads(out.getvalue())["agents"]["dl0009-codex"]["state"], "done")

        # 2) Existing runner.log must also remain byte-for-byte untouched on ConfigError.
        log_path.write_text("existing-line\n", encoding="utf-8")
        log_before = log_path.read_bytes()
        out = io.StringIO()
        with mock.patch("herdr_review.herdr.Herdr.agent_get", return_value=fake_done), redirect_stdout(out):
            self.assertEqual(cmd_status(args, broken_env), 0)
        self.assertEqual(log_path.read_bytes(), log_before)
        self.assertEqual((dl_dir / "status.json").read_bytes(), status_before)

        # 3) Custom environ passed to cmd_status is honored (even when os.environ points to a broken config),
        #    so secrets from the custom config are masked in live background output.
        secret_val = "super-secret-custom-env-token-999"
        custom_cfg = self.root / "custom-ro-config.yaml"
        custom_cfg.write_text(
            "profiles:\n"
            "  codex:\n"
            "    kind: codex\n"
            "    args: []\n"
            "    env:\n"
            f"      OPENAI_API_KEY: {secret_val}\n"
            "presets:\n"
            "  default:\n"
            "    reviewers: [codex]\n"
            "    orchestrator: codex\n"
            "    fixer: codex\n",
            encoding="utf-8",
        )
        custom_env = {
            "HERDR_REVIEW_CONFIG": str(custom_cfg),
            "HERDR_SESSION": "sess-ro",
            "HERDR_SOCKET_PATH": "/tmp/ro.sock",
        }
        live_wrappers = LiveWrappers(self)
        live_wrappers.hold(register_wrapper(dl_dir, "dl0009-codex", 6161, command=f"env KEY={secret_val} pytest"))
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HERDR_REVIEW_CONFIG": str(self.root / "os-missing.yaml")}, clear=False), \
                mock.patch("herdr_review.herdr.Herdr.agent_get", return_value=fake_done), \
                redirect_stdout(out):
            self.assertEqual(cmd_status(args, custom_env), 0)
        payload = json.loads(out.getvalue())
        bg = payload["agents"]["dl0009-codex"]["background"]
        self.assertIsNotNone(bg)
        self.assertNotIn(secret_val, bg)
        self.assertIn("***", bg)
        self.assertEqual(log_path.read_bytes(), log_before)
        self.assertEqual((dl_dir / "status.json").read_bytes(), status_before)

    def test_title_flag_parsed_on_launch_delegate_and_design_review(self):
        p = build_parser()
        self.assertEqual(p.parse_args(["launch", "--title", "auth retry"]).title, "auth retry")
        self.assertIsNone(p.parse_args(["launch"]).title)
        self.assertEqual(p.parse_args(["design-review", "--design", "d.md", "--title", "spec v2"]).title, "spec v2")
        self.assertIsNone(p.parse_args(["design-review", "--design", "d.md"]).title)
        self.assertEqual(
            p.parse_args(["delegate", "--profile", "codex", "--mode", "subagent", "--plan", "p.md", "--title", "tab-names"]).title,
            "tab-names",
        )
        self.assertIsNone(p.parse_args(["delegate", "--profile", "codex", "--mode", "subagent", "--plan", "p.md"]).title)

        # Verify cmd_launch, cmd_delegate, cmd_design_review forward title and print tab_label / title
        out = io.StringIO()
        launch_res = {
            "run_id": "hr1234", "run_dir": "/r/hr1234", "orchestrator": "hr1234-orch",
            "tab": "w1:t2", "pane": "w1:p2", "tab_title": "auth retry", "tab_label": "rv auth retry: orch",
            "reviewers": ["codex"], "skipped": [], "base": "master", "merge_base": "0" * 40,
            "scope": "commits", "uncommitted": [], "untracked": None, "autodecide": False, "layout": "tabs",
            "warnings": [], "hints": {"focus": "f", "status": "s"},
        }
        with mock.patch.dict(os.environ, self.base_env, clear=False), \
                mock.patch("herdr_review.cli.launch", return_value=launch_res) as mock_launch, \
                redirect_stdout(out):
            self.assertEqual(main(["launch", "--title", "auth retry"]), 0)
        self.assertEqual(mock_launch.call_args.args[0].title, "auth retry")
        self.assertIn("вкладка w1:t2 «rv auth retry: orch»", out.getvalue())

        out = io.StringIO()
        dl_res = {
            "run_id": "dl1234", "run_dir": "/r/dl1234", "handoff_prompt": "/r/dl1234/handoff.md",
            "workdir": "/w", "is_git": True, "branch": "feat", "head": "abc", "agent": "dl1234-codex",
            "profile": "codex", "kind": "codex", "mode": "subagent", "skill": "superpowers:subagent-driven-development",
            "phase": "delegated", "tab": "w1:t2", "pane": "w1:p2", "tab_title": "tab-names", "tab_label": "dl: tab-names",
            "docs": {}, "warnings": [], "hints": {"focus": "f", "status": "s", "close": "c"},
        }
        with mock.patch.dict(os.environ, self.base_env, clear=False), \
                mock.patch("herdr_review.cli.launch_delegate", return_value=dl_res) as mock_dl, \
                redirect_stdout(out):
            self.assertEqual(main(["delegate", "--profile", "codex", "--mode", "subagent", "--plan", "p.md", "--title", "tab-names"]), 0)
        self.assertEqual(mock_dl.call_args.args[0].title, "tab-names")
        self.assertIn("вкладка w1:t2 «dl: tab-names»", out.getvalue())

        out = io.StringIO()
        dr_res = {
            "run_id": "dr1234", "run_dir": "/r/dr1234", "caller_prompt": "/r/dr1234/caller.md",
            "workdir": "/w", "is_git": True, "branch": "feat", "reviewers": ["codex"], "skipped": [],
            "docs": {}, "autodecide": False, "layout": "tabs", "tab_title": "spec v2", "warnings": [],
            "hints": {"start": "st", "status": "s"},
        }
        with mock.patch.dict(os.environ, self.base_env, clear=False), \
                mock.patch("herdr_review.cli.prepare_design_review", return_value=dr_res) as mock_dr, \
                redirect_stdout(out):
            self.assertEqual(main(["design-review", "--design", "d.md", "--title", "spec v2"]), 0)
        self.assertEqual(mock_dr.call_args.args[0].title, "spec v2")

    def test_status_overlays_live_state_on_finished_unclosed_delegate(self):
        repo = self._make_git_repo("fin-live")
        slug = project_slug(repo)
        dl_dir = self._make_run(
            slug,
            "20261215-100001-dl0001",
            run_kind="delegate",
            repo=repo,
            phase="finished",
            symlink_name="latest-delegate",
            extra_run={
                "is_git": True, "branch": "feat", "mode": "subagent", "tab_title": "tab-names",
                "worker": {"name": "dl0001-codex", "profile": "codex", "kind": "codex"},
            },
            extra_status={"is_git": True, "branch": "feat", "mode": "subagent", "tab_title": "tab-names"},
        )
        st = RunStatus.load(dl_dir)
        st.add_agent("dl0001-codex", role="delegate", profile="codex", kind="codex", state="done", tab="w1:t2", pane="w1:p2")

        # phase == "finished", closed_at is None -> live overlay runs and reports live "working"
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.base_env, clear=False), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                mock.patch("herdr_review.cli.DelegateWorkflow") as mock_wf, \
                redirect_stdout(out):
            mock_wf.return_value.live_agent_view.return_value = {"state": "working", "reason": None, "background": None}
            self.assertEqual(main(["status", "--kind", "delegate", "--json"]), 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["agents"]["dl0001-codex"]["state"], "working")
        self.assertIsNone(payload["agents"]["dl0001-codex"]["since_sec"])
        mock_wf.assert_called_once()

        # Also check text output shows `title: tab-names`
        out_txt = io.StringIO()
        with mock.patch.dict(os.environ, self.base_env, clear=False), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                mock.patch("herdr_review.cli.DelegateWorkflow") as mock_wf, \
                redirect_stdout(out_txt):
            mock_wf.return_value.live_agent_view.return_value = {"state": "working", "reason": None, "background": None}
            self.assertEqual(main(["status", "--kind", "delegate"]), 0)
        self.assertIn("title: tab-names", out_txt.getvalue())

        # Once closed_at is set -> no live overlay is performed
        st = RunStatus.load(dl_dir)
        st.set("closed_at", "2026-12-15T10:15:00+00:00")
        st.save()
        out2 = io.StringIO()
        with mock.patch.dict(os.environ, self.base_env, clear=False), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                mock.patch("herdr_review.cli.DelegateWorkflow") as mock_wf2, \
                redirect_stdout(out2):
            self.assertEqual(main(["status", "--kind", "delegate", "--json"]), 0)
        mock_wf2.assert_not_called()
        payload2 = json.loads(out2.getvalue())
        self.assertEqual(payload2["agents"]["dl0001-codex"]["state"], "done")
        self.assertIsInstance(payload2["agents"]["dl0001-codex"]["since_sec"], int)

    def test_status_json_shows_unknown_not_done_when_live_probe_times_out(self):
        repo = self._make_git_repo("fin-timeout")
        slug = project_slug(repo)
        dl_dir = self._make_run(
            slug,
            "20261215-100002-dl0002",
            run_kind="delegate",
            repo=repo,
            phase="finished",
            symlink_name="latest-delegate",
            extra_run={
                "is_git": True, "branch": "feat", "mode": "subagent", "tab_title": "tab-names",
                "worker": {"name": "dl0002-codex", "profile": "codex", "kind": "codex"},
            },
            extra_status={"is_git": True, "branch": "feat", "mode": "subagent", "tab_title": "tab-names"},
        )
        st = RunStatus.load(dl_dir)
        st.add_agent("dl0002-codex", role="delegate", profile="codex", kind="codex", state="done", tab="w1:t2", pane="w1:p2")

        out = io.StringIO()
        timeout_res = HerdrResult(False, 124, error_code="timeout", message="herdr call timed out")
        with mock.patch.dict(os.environ, self.base_env, clear=False), \
                mock.patch("herdr_review.herdr.Herdr.agent_get", return_value=timeout_res) as mock_get, \
                redirect_stdout(out):
            self.assertEqual(main(["status", "--run", str(dl_dir), "--json"]), 0)
        mock_get.assert_called_once_with("dl0002-codex")
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["agents"]["dl0002-codex"]["state"], "unknown")
        self.assertEqual(payload["agents"]["dl0002-codex"]["reason"], "timeout: herdr call timed out")
        self.assertIsNone(payload["agents"]["dl0002-codex"]["since_sec"])

    def test_queue_line_shows_tab_title_when_present(self):
        from herdr_review.cli import queue_line
        base = {"held": True, "pid": 42, "agent": "hr1234-codex", "run_id": "hr1234", "command": "pytest", "since_sec": 12}
        self.assertEqual(
            queue_line({**base, "tab_title": "tab-names"}),
            "очередь сборок: занята — hr1234-codex (прогон hr1234 · tab-names): pytest, 12 с",
        )
        self.assertEqual(
            queue_line(base),
            "очередь сборок: занята — hr1234-codex (прогон hr1234): pytest, 12 с",
        )
        self.assertEqual(
            queue_line({**base, "tab_title": None}),
            "очередь сборок: занята — hr1234-codex (прогон hr1234): pytest, 12 с",
        )
        self.assertEqual(
            queue_line({**base, "tab_title": "   "}),
            "очередь сборок: занята — hr1234-codex (прогон hr1234): pytest, 12 с",
        )

    def test_status_json_normalizes_tab_title_and_falls_back_to_run_json(self):
        repo = self._make_git_repo("status-title")
        slug = project_slug(repo)

        # 1) run.json-only tab_title fallback (status.json omits tab_title)
        run_only = self._make_run(
            slug,
            "20261216-100001-hr0001",
            run_kind="review",
            repo=repo,
            phase="finished",
            extra_run={"tab_title": "  from-run  "},
        )
        out_json = io.StringIO()
        out_txt = io.StringIO()
        with redirect_stdout(out_json):
            self.assertEqual(main(["status", "--run", str(run_only), "--json"]), 0)
        with redirect_stdout(out_txt):
            self.assertEqual(main(["status", "--run", str(run_only)]), 0)
        self.assertEqual(json.loads(out_json.getvalue())["tab_title"], "from-run")
        self.assertIn("title: from-run", out_txt.getvalue())

        # 2) Whitespace-only status.json tab_title falls back to run.json tab_title in --json
        ws_with_run = self._make_run(
            slug,
            "20261216-100002-hr0002",
            run_kind="review",
            repo=repo,
            phase="finished",
            extra_run={"tab_title": "  fallback-title  "},
            extra_status={"tab_title": "   \t "},
        )
        out_json = io.StringIO()
        with redirect_stdout(out_json):
            self.assertEqual(main(["status", "--run", str(ws_with_run), "--json"]), 0)
        self.assertEqual(json.loads(out_json.getvalue())["tab_title"], "fallback-title")

        # 3) Whitespace-only status.json tab_title WITHOUT run.json tab_title normalizes to None in --json
        ws_no_run = self._make_run(
            slug,
            "20261216-100003-hr0003",
            run_kind="review",
            repo=repo,
            phase="finished",
            extra_status={"tab_title": "   \t "},
        )
        out_json = io.StringIO()
        out_txt = io.StringIO()
        with redirect_stdout(out_json):
            self.assertEqual(main(["status", "--run", str(ws_no_run), "--json"]), 0)
        with redirect_stdout(out_txt):
            self.assertEqual(main(["status", "--run", str(ws_no_run)]), 0)
        payload = json.loads(out_json.getvalue())
        self.assertIn("tab_title", payload)
        self.assertIsNone(payload["tab_title"])
        self.assertNotIn("title:", out_txt.getvalue())

        # 4) Legacy run with no tab_title in either file keeps tab_title absent
        legacy = self._make_run(
            slug,
            "20261216-100004-hr0004",
            run_kind="review",
            repo=repo,
            phase="finished",
        )
        out_json = io.StringIO()
        with redirect_stdout(out_json):
            self.assertEqual(main(["status", "--run", str(legacy), "--json"]), 0)
        self.assertNotIn("tab_title", json.loads(out_json.getvalue()))


class ReportCliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.runs = self.root / "runs"
        self.config = self.root / "config.yaml"
        self.config.write_text(
            "profiles:\n  codex: {kind: codex}\n"
            "presets:\n  default: {reviewers: [codex], orchestrator: codex, fixer: codex}\n"
            f"settings: {{runs_dir: {self.runs}}}\n",
            encoding="utf-8",
        )
        self.config_env = {"HERDR_REVIEW_CONFIG": str(self.config)}

    def _make_git_repo(self, name: str = "app") -> Path:
        repo = self.root / name
        repo.mkdir(parents=True)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
        return gitutil.repo_root(repo)

    def _make_run(
        self,
        project: str,
        dirname: str,
        *,
        run_kind: str = "review",
        repo: Path,
        phase: str = "finished",
        symlink_name: str | None = None,
        extra_run: dict | None = None,
        extra_status: dict | None = None,
    ) -> Path:
        run_dir = self.runs / project / dirname
        run_dir.mkdir(parents=True, exist_ok=True)
        run_json = {
            "run_kind": run_kind,
            "run_id": dirname.split("-")[-1],
            "repo": str(repo),
            "branch": "feat/demo",
            "base": "master",
            "scope": "commits",
            "head": "deadbeef",
            "merge_base": "1111aaaa",
            "layout": "tabs",
            "reviewers": [{"profile": "codex", "name": f"{dirname.split('-')[-1]}-codex", "kind": "codex"}],
            **(extra_run or {}),
        }
        (run_dir / "run.json").write_text(json.dumps(run_json), encoding="utf-8")
        status_fields = {
            "run_id": run_json["run_id"],
            "run_kind": run_kind,
            "repo": str(repo),
            "branch": "feat/demo",
            "base": "master",
            "layout": "tabs",
            "phase": phase,
            **(extra_status or {}),
        }
        st = RunStatus.create(run_dir, **status_fields)
        st.save()
        if symlink_name:
            link = self.runs / project / symlink_name
            link.unlink(missing_ok=True)
            link.symlink_to(run_dir.name)
        return run_dir.resolve()

    def test_report_parser_flags_and_errors(self):
        p = build_parser()

        args = p.parse_args(["report"])
        self.assertEqual(args.cmd, "report")
        self.assertIsNone(status_run_spec(args))
        self.assertIsNone(args.kind)
        self.assertIsNone(args.artifact)
        self.assertIsNone(args.review)
        self.assertIs(args.json, False)

        args = p.parse_args(["report", "latest", "--kind", "review", "--json"])
        self.assertEqual(status_run_spec(args), "latest")
        self.assertEqual(args.kind, "review")
        self.assertIs(args.json, True)

        args = p.parse_args(["report", "--run", "/r", "--review", "a", "--review", "b"])
        self.assertEqual(status_run_spec(args), "/r")
        self.assertEqual(args.review, ["a", "b"])
        self.assertIsNone(args.artifact)

        args = p.parse_args(["report", "/r", "--artifact", "issues", "--json"])
        self.assertEqual(status_run_spec(args), "/r")
        self.assertEqual(args.artifact, "issues")
        self.assertIsNone(args.review)
        self.assertIs(args.json, True)

        for kind in ("review", "design-review", "delegate"):
            self.assertEqual(p.parse_args(["report", "--kind", kind]).kind, kind)

        for bad in (
            ["report", "--kind", "bogus"],
            ["report", "--artifact", "issues", "--review", "codex"],
        ):
            with self.subTest(argv=bad):
                with redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        p.parse_args(bad)
                self.assertEqual(ctx.exception.code, 2)

    def test_cmd_report_resolution_parity_and_read_only(self):
        from herdr_review.cli import cmd_report

        repo = self._make_git_repo("reporepo")
        slug = project_slug(repo)
        review_dir = self._make_run(
            slug,
            "20261207-100001-hr0001",
            run_kind="review",
            repo=repo,
            symlink_name="latest",
        )
        design_dir = self._make_run(
            slug,
            "20261207-100002-dr0001",
            run_kind="design-review",
            repo=repo,
            symlink_name="latest-design-review",
            extra_run={"scope": None, "head": None, "merge_base": None},
        )
        # 0. Before report.md exists, default text falls back cleanly with exit 0
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.config_env, clear=True), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                mock.patch("herdr_review.cli.Herdr") as mock_herdr, \
                redirect_stdout(out):
            self.assertEqual(main(["report"]), 0)
        self.assertIn("report.md ещё не создан", out.getvalue())
        mock_herdr.assert_not_called()

        (review_dir / "report.md").write_text("# Final Report\nAll clear.\n", encoding="utf-8")
        (review_dir / "issues.md").write_text("| # | Title |\n", encoding="utf-8")
        (design_dir / "report.md").write_text("# Design Report\nLooks solid.\n", encoding="utf-8")

        review_status_before = (review_dir / "status.json").read_bytes()
        design_status_before = (design_dir / "status.json").read_bytes()

        # 1. Bare `report` resolves `latest` (code review): text prints report.md, --json prints metadata+index
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.config_env, clear=True), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                mock.patch("herdr_review.cli.Herdr") as mock_herdr, \
                redirect_stdout(out):
            self.assertEqual(main(["report"]), 0)
        self.assertEqual(out.getvalue(), "# Final Report\nAll clear.\n")
        mock_herdr.assert_not_called()

        out = io.StringIO()
        with mock.patch.dict(os.environ, self.config_env, clear=True), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                mock.patch("herdr_review.cli.Herdr") as mock_herdr, \
                redirect_stdout(out):
            self.assertEqual(main(["report", "--json"]), 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["run_id"], "hr0001")
        self.assertEqual(payload["run_kind"], "review")
        self.assertEqual(payload["run_dir"], str(review_dir))
        self.assertEqual(payload["artifacts"]["report"]["name"], "report.md")
        self.assertEqual(payload["artifacts"]["issues"]["name"], "issues.md")
        self.assertNotIn("content", payload["artifacts"]["report"])
        mock_herdr.assert_not_called()

        # 2. Explicit <design-review-dir> succeeds with default --kind=None, fails with --kind review
        out = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch("herdr_review.cli.Herdr") as mock_herdr, \
                redirect_stdout(out):
            self.assertEqual(main(["report", str(design_dir)]), 0)
        self.assertEqual(out.getvalue(), "# Design Report\nLooks solid.\n")
        mock_herdr.assert_not_called()

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(["report", "--kind", "review", str(design_dir)]), 1)
        self.assertIn(f"{design_dir} is a design-review run, not review", err.getvalue())

        # 3. HERDR_REVIEW_RUN is honored when --kind is omitted; works with missing HERDR_REVIEW_CONFIG & no HERDR_ENV
        env_with_run = {
            "HERDR_REVIEW_RUN": str(design_dir),
            "HERDR_REVIEW_CONFIG": str(self.root / "nonexistent-config.yaml"),
        }
        out = io.StringIO()
        with mock.patch("herdr_review.cli.Herdr") as mock_herdr, redirect_stdout(out):
            rc = cmd_report(build_parser().parse_args(["report"]), env_with_run)
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), "# Design Report\nLooks solid.\n")
        mock_herdr.assert_not_called()

        # HERDR_REVIEW_RUN pointing at design-review is ignored when --kind review is explicit (resolves latest review)
        env_with_design_and_cfg = {**self.config_env, "HERDR_REVIEW_RUN": str(design_dir)}
        out = io.StringIO()
        with mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                mock.patch("herdr_review.cli.Herdr") as mock_herdr, \
                redirect_stdout(out):
            rc = cmd_report(build_parser().parse_args(["report", "--kind", "review"]), env_with_design_and_cfg)
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), "# Final Report\nAll clear.\n")
        mock_herdr.assert_not_called()

        # Direct cmd_report with completely empty environ + explicit run_dir
        out = io.StringIO()
        with mock.patch("herdr_review.cli.Herdr") as mock_herdr, redirect_stdout(out):
            rc = cmd_report(build_parser().parse_args(["report", "--run", str(review_dir), "--json"]), {})
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["run_id"], "hr0001")
        mock_herdr.assert_not_called()

        # 4. Read-only invariants: no runner.log created, status.json byte-for-byte unchanged
        self.assertFalse((review_dir / "runner.log").exists())
        self.assertFalse((design_dir / "runner.log").exists())
        self.assertEqual((review_dir / "status.json").read_bytes(), review_status_before)
        self.assertEqual((design_dir / "status.json").read_bytes(), design_status_before)

        # 5. Missing or corrupt status.json exits 1
        missing_dir = self.root / "empty-run"
        missing_dir.mkdir()
        err = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stderr(err):
            self.assertEqual(main(["report", str(missing_dir)]), 1)
        self.assertIn("status.json", err.getvalue())

        corrupt_dir = self.root / "corrupt-run"
        corrupt_dir.mkdir()
        (corrupt_dir / "status.json").write_text("{not-json", encoding="utf-8")
        err = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stderr(err):
            self.assertEqual(main(["report", str(corrupt_dir)]), 1)
        self.assertIn("status.json", err.getvalue())

        # 6. Invalid run_kind in run.json exits 1
        bad_kind_dir = self.root / "bad-kind-run"
        bad_kind_dir.mkdir()
        RunStatus.create(bad_kind_dir, run_id="hrbad", repo=str(repo), layout="tabs")
        (bad_kind_dir / "run.json").write_text(json.dumps({"run_kind": "bogus"}), encoding="utf-8")
        err = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stderr(err):
            self.assertEqual(main(["report", str(bad_kind_dir)]), 1)
        self.assertIn("unknown run kind", err.getvalue())

    def test_cmd_report_artifact_and_review_modes(self):
        repo = self._make_git_repo("artrepo")
        slug = project_slug(repo)
        run_dir = self._make_run(
            slug,
            "20261207-110001-hr0002",
            run_kind="review",
            repo=repo,
            symlink_name="latest",
            extra_run={
                "reviewers": [
                    {"profile": "codex", "name": "hr0002-codex", "kind": "codex"},
                    {"profile": "opus", "name": "hr0002-opus", "kind": "claude"},
                ],
            },
        )
        st = RunStatus.load(run_dir)
        st.add_agent("hr0002-codex", role="reviewer", profile="codex", kind="codex", state="collected", result_ok=True)
        st.add_agent("hr0002-opus", role="reviewer", profile="opus", kind="claude", state="collected", result_ok=True)

        issues_text = "| # | Severity | Title |\n|---|---|---|\n| 1 | Critical | Race |\n"
        (run_dir / "issues.md").write_text(issues_text, encoding="utf-8")
        (run_dir / "fix-auto.md").write_text(
            "## Fixes to apply\n- guard lock\n\n## Files changed during the review\nBOILERPLATE\n",
            encoding="utf-8",
        )
        (run_dir / "reviews").mkdir(exist_ok=True)
        codex_text = "### Assessment\n**Ready to merge:** No\n"
        opus_text = "### Assessment\n**Ready to merge:** Yes\n"
        (run_dir / "reviews" / "codex.md").write_text(codex_text, encoding="utf-8")
        (run_dir / "reviews" / "opus.md").write_text(opus_text, encoding="utf-8")

        # --artifact issues (plain text and --json)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(out):
            self.assertEqual(main(["report", str(run_dir), "--artifact", "issues"]), 0)
        self.assertEqual(out.getvalue(), issues_text)

        out = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(out):
            self.assertEqual(main(["report", str(run_dir), "--artifact", "issues", "--json"]), 0)
        art_payload = json.loads(out.getvalue())
        self.assertEqual(art_payload["artifact"], "issues")
        self.assertEqual(art_payload["content"], issues_text)
        self.assertIs(art_payload["truncated"], False)

        # --artifact fix-tasks strips boilerplate
        out = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(out):
            self.assertEqual(main(["report", str(run_dir), "--artifact", "fix-tasks"]), 0)
        self.assertIn("--- fix-auto.md ---\n", out.getvalue())
        self.assertIn("- guard lock", out.getvalue())
        self.assertNotIn("BOILERPLATE", out.getvalue())

        # --review codex (plain text and --json)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(out):
            self.assertEqual(main(["report", str(run_dir), "--review", "codex"]), 0)
        self.assertEqual(out.getvalue(), codex_text)

        out = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(out):
            self.assertEqual(main(["report", str(run_dir), "--review", "codex", "--json"]), 0)
        rev_payload = json.loads(out.getvalue())
        self.assertIn("codex", rev_payload["reviews"])
        self.assertEqual(rev_payload["reviews"]["codex"]["content"], codex_text)
        self.assertIs(rev_payload["reviews"]["codex"]["collected"], True)
        self.assertIs(rev_payload["reviews"]["codex"]["truncated"], False)

        # Repeatable --review preserves order and adds headers in plain text
        out = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(out):
            self.assertEqual(main(["report", str(run_dir), "--review", "opus", "--review", "codex"]), 0)
        self.assertIn("--- review: opus ---\n", out.getvalue())
        self.assertIn("--- review: codex ---\n", out.getvalue())
        self.assertLess(out.getvalue().index("--- review: opus ---"), out.getvalue().index("--- review: codex ---"))

        # Missing artifact, unknown/empty artifact, traversal/empty --review -> exit 1 with stderr
        for bad_flags, expected_substr in (
            (["--artifact", "decisions"], "decisions"),
            (["--artifact", "unknown-selector"], "unknown artifact"),
            (["--artifact", ""], "unknown artifact"),
            (["--review", "../run"], "invalid reviewer profile"),
            (["--review", ""], "invalid reviewer profile"),
            (["--review", "missing-prof"], "not found"),
        ):
            with self.subTest(bad_flags=bad_flags):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(out), redirect_stderr(err):
                    rc = main(["report", str(run_dir), *bad_flags])
                self.assertEqual(rc, 1)
                self.assertEqual(out.getvalue(), "")
                self.assertIn(expected_substr, err.getvalue())

    def test_cmd_report_caller_is_run_tab_and_delegate_artifacts(self):
        from herdr_review.cli import cmd_report

        repo = self._make_git_repo("dlreport")
        slug = project_slug(repo)
        dl_dir = self._make_run(
            slug,
            "20261215-120001-dl0001",
            run_kind="delegate",
            repo=repo,
            symlink_name="latest-delegate",
            extra_run={
                "scope": None,
                "merge_base": None,
                "tab_title": "tab-names",
                "mode": "subagent",
                "skill": "superpowers:subagent-driven-development",
                "herdr_session": "sess-1",
                "herdr_socket_path": "/tmp/herdr.sock",
                "docs": {
                    "plan": {"original": "/ext/plan.md", "canonical": "/ext/plan.md", "staged": str(self.runs / "p"), "path": str(self.runs / "p")},
                },
            },
            extra_status={"tab_title": "tab-names", "mode": "subagent", "skill": "superpowers:subagent-driven-development"},
        )
        st = RunStatus.load(dl_dir)
        st.add_agent("dl0001-codex", role="delegate", profile="codex", kind="codex", state="done", tab="w1:t2", pane="w1:p2")
        (dl_dir / "handoff.md").write_text("# Handoff\n", encoding="utf-8")
        (dl_dir / "docs").mkdir()
        (dl_dir / "docs" / "plan.md").write_text("# Plan\n", encoding="utf-8")
        (dl_dir / "docs" / "context.md").write_text("# Context\n", encoding="utf-8")
        (dl_dir / "docs" / "instructions.md").write_text("# Instructions\n", encoding="utf-8")

        p = build_parser()
        args = p.parse_args(["report", "--run", str(dl_dir), "--json"])

        # Same session & matching tab -> caller_is_run_tab: True
        same_env = {"HERDR_SESSION": "sess-1", "HERDR_SOCKET_PATH": "/tmp/herdr.sock", "HERDR_TAB_ID": "w1:t2"}
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cmd_report(args, same_env), 0)
        payload = json.loads(out.getvalue())
        self.assertIs(payload["caller_is_run_tab"], True)
        self.assertEqual(payload["tab_title"], "tab-names")

        # Same session & different tab -> caller_is_run_tab: False
        other_tab_env = {**same_env, "HERDR_TAB_ID": "w1:t1"}
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cmd_report(args, other_tab_env), 0)
        self.assertIs(json.loads(out.getvalue())["caller_is_run_tab"], False)

        # Different session & same tab ID -> caller_is_run_tab: False
        other_sess_env = {"HERDR_SESSION": "sess-2", "HERDR_SOCKET_PATH": "/tmp/other.sock", "HERDR_TAB_ID": "w1:t2"}
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cmd_report(args, other_sess_env), 0)
        self.assertIs(json.loads(out.getvalue())["caller_is_run_tab"], False)

        # Delegate artifact selectors work through CLI
        for sel, expected in (
            ("handoff", "# Handoff\n"),
            ("plan", "# Plan\n"),
            ("context", "# Context\n"),
            ("instructions", "# Instructions\n"),
        ):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cmd_report(p.parse_args(["report", "--run", str(dl_dir), "--artifact", sel]), {}), 0)
            self.assertEqual(out.getvalue(), expected)

        # Help text lists the new artifact selectors
        help_text = io.StringIO()
        with redirect_stdout(help_text):
            with self.assertRaises(SystemExit):
                p.parse_args(["report", "--help"])
        for sel in ("handoff", "design", "context", "instructions"):
            self.assertIn(sel, help_text.getvalue())

    def test_report_kind_any_single_candidate_and_non_git_delegate(self):
        p = build_parser()
        # Parser accepts `--kind any` on report ONLY; status and close MUST reject it
        self.assertEqual(p.parse_args(["report", "--kind", "any"]).kind, "any")
        for cmd in ("status", "close"):
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    p.parse_args([cmd, "--kind", "any"])
            self.assertEqual(ctx.exception.code, 2)

        # 0 candidates -> RunnerError with exact message
        empty_repo = self._make_git_repo("emptyrepo")
        with self.assertRaisesRegex(RunnerError, "no review or delegate runs for this workspace under"):
            resolve_any_report_run(None, self.config_env, empty_repo)

        err = io.StringIO()
        with mock.patch.dict(os.environ, self.config_env, clear=True), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=empty_repo), \
                redirect_stderr(err):
            self.assertEqual(main(["report", "--kind", "any", "--json"]), 1)
        self.assertIn("no review or delegate runs for this workspace", err.getvalue())

        # Only review exists -> resolves review
        rv_repo = self._make_git_repo("onlyrv")
        rv_dir = self._make_run(
            project_slug(rv_repo),
            "20261215-100001-hr0001",
            run_kind="review",
            repo=rv_repo,
            symlink_name="latest",
            extra_run={"tab_title": "rev-only"},
            extra_status={"tab_title": "rev-only"},
        )
        self.assertEqual(resolve_any_report_run(None, self.config_env, rv_repo), (rv_dir, []))
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.config_env, clear=True), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=rv_repo), \
                redirect_stdout(out):
            self.assertEqual(main(["report", "--kind", "any", "--json"]), 0)
        payload = json.loads(out.getvalue())
        self.assertNotIn("ambiguous", payload)
        self.assertEqual(payload["run_kind"], "review")
        self.assertEqual(payload["run_dir"], str(rv_dir))

        # Only delegate exists in git repo -> resolves delegate
        dl_repo = self._make_git_repo("onlydl")
        dl_dir = self._make_run(
            project_slug(dl_repo),
            "20261215-100002-dl0001",
            run_kind="delegate",
            repo=dl_repo,
            symlink_name="latest-delegate",
            extra_run={"scope": None, "merge_base": None, "tab_title": "del-only"},
            extra_status={"tab_title": "del-only"},
        )
        self.assertEqual(resolve_any_report_run(None, self.config_env, dl_repo), (dl_dir, []))

        # Non-git workspace with only delegate -> resolves delegate cleanly
        nongit = (self.root / "nongit-ws").resolve()
        nongit.mkdir()
        ng_dir = self._make_run(
            project_slug(nongit),
            "20261215-100003-dl0002",
            run_kind="delegate",
            repo=nongit,
            symlink_name="latest-delegate",
            extra_run={"is_git": False, "branch": None, "scope": None, "head": None, "merge_base": None, "tab_title": "notes"},
            extra_status={"is_git": False, "branch": None, "tab_title": "notes"},
        )
        self.assertEqual(resolve_any_report_run(None, self.config_env, nongit), (ng_dir, []))
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.config_env, clear=True), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=nongit), \
                redirect_stdout(out):
            self.assertEqual(main(["report", "--kind", "any", "--json"]), 0)
        ng_payload = json.loads(out.getvalue())
        self.assertEqual(ng_payload["run_kind"], "delegate")
        self.assertEqual(ng_payload["run_dir"], str(ng_dir))
        self.assertIsNone(ng_payload["branch"])

    def test_report_kind_any_unclosed_beats_newer_closed_and_ignores_dangling_symlink(self):
        repo = self._make_git_repo("unclosedrepo")
        slug = project_slug(repo)
        dl_dir = self._make_run(
            slug,
            "20261215-100000-dl0001",
            run_kind="delegate",
            repo=repo,
            phase="delegated",
            symlink_name="latest-delegate",
            extra_run={"scope": None, "merge_base": None, "tab_title": "del-open"},
            extra_status={
                "started_at": "2026-12-15T10:00:00+00:00",
                "finished_at": None,
                "closed_at": None,
                "tab_title": "del-open",
            },
        )
        rv_dir = self._make_run(
            slug,
            "20261215-130000-hr0001",
            run_kind="review",
            repo=repo,
            phase="finished",
            symlink_name="latest",
            extra_run={"tab_title": "rev-closed"},
            extra_status={
                "started_at": "2026-12-15T12:00:00+00:00",
                "finished_at": "2026-12-15T13:00:00+00:00",
                "closed_at": "2026-12-15T13:05:00+00:00",
                "tab_title": "rev-closed",
            },
        )
        # Unclosed earlier delegate beats newer closed review
        self.assertEqual(resolve_any_report_run(None, self.config_env, repo), (dl_dir, []))
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.config_env, clear=True), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                redirect_stdout(out):
            self.assertEqual(main(["report", "--kind", "any", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["run_dir"], str(dl_dir))

        # Reverse: unclosed earlier review beats newer closed delegate
        st_dl = RunStatus.load(dl_dir)
        st_dl.set("phase", "finished")
        st_dl.set("finished_at", "2026-12-15T14:00:00+00:00")
        st_dl.set("closed_at", "2026-12-15T14:05:00+00:00")
        st_dl.save()
        st_rv = RunStatus.load(rv_dir)
        st_rv.set("closed_at", None)
        st_rv.save()
        self.assertEqual(resolve_any_report_run(None, self.config_env, repo), (rv_dir, []))

        # Dangling `latest` symlink + valid `latest-delegate` -> selects delegate without error
        proj_dir = self.runs / slug
        (proj_dir / "latest").unlink()
        (proj_dir / "latest").symlink_to("20261215-999999-missing")
        self.assertEqual(resolve_any_report_run(None, self.config_env, repo), (dl_dir, []))

        # Wrong-repo `latest` target + valid `latest-delegate` -> ignores wrong repo, selects delegate
        other_repo = self._make_git_repo("otherrepo")
        wrong_rv = self._make_run(
            slug,
            "20261215-150000-hr9999",
            run_kind="review",
            repo=other_repo,
            phase="finished",
            symlink_name="latest",
            extra_status={"closed_at": None},
        )
        self.assertNotEqual(wrong_rv, dl_dir)
        self.assertEqual(resolve_any_report_run(None, self.config_env, repo), (dl_dir, []))

        # Corrupt status.json on `latest` + valid `latest-delegate` -> ignores corrupt, selects delegate
        bad_rv = proj_dir / "20261215-160000-hrbad"
        bad_rv.mkdir()
        (bad_rv / "status.json").write_text("{corrupt", encoding="utf-8")
        (proj_dir / "latest").unlink()
        (proj_dir / "latest").symlink_to(bad_rv.name)
        self.assertEqual(resolve_any_report_run(None, self.config_env, repo), (dl_dir, []))

        # Non-UTF-8 corrupted status.json on `latest` + valid `latest-delegate` -> skips non-UTF-8, selects delegate
        non_utf8_rv = proj_dir / "20261215-160500-hrbin"
        non_utf8_rv.mkdir()
        (non_utf8_rv / "status.json").write_bytes(b"\xff\xfe")
        (proj_dir / "latest").unlink()
        (proj_dir / "latest").symlink_to(non_utf8_rv.name)
        self.assertEqual(resolve_any_report_run(None, self.config_env, repo), (dl_dir, []))
        out_bin = io.StringIO()
        with mock.patch.dict(os.environ, self.config_env, clear=True), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                redirect_stdout(out_bin):
            self.assertEqual(main(["report", "--kind", "any", "--json"]), 0)
        self.assertEqual(json.loads(out_bin.getvalue())["run_dir"], str(dl_dir))

        # Explicit report against non-UTF-8 status.json exits 1 cleanly (no uncaught UnicodeDecodeError)
        err_bin = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stderr(err_bin):
            self.assertEqual(main(["report", str(non_utf8_rv)]), 1)
        self.assertIn("status.json", err_bin.getvalue())

        # Stray `latest` symlink pointing at the delegate run must not cause duplicate/ambiguous result
        (proj_dir / "latest").unlink()
        (proj_dir / "latest").symlink_to(dl_dir.name)
        self.assertEqual(resolve_any_report_run(None, self.config_env, repo), (dl_dir, []))

        # Legacy bare-basename `latest` fallback works when project_slug has no `latest`
        legacy_repo = self._make_git_repo("legacyapp")
        legacy_rv = self._make_run(
            basename_slug(legacy_repo),
            "20261215-110000-hrleg",
            run_kind="review",
            repo=legacy_repo,
            symlink_name="latest",
        )
        self.assertEqual(resolve_any_report_run(None, self.config_env, legacy_repo), (legacy_rv, []))

        # Legacy bare-basename `latest` belonging to another checkout is ignored
        other_legacy = self._make_git_repo("sub/legacyapp")
        with self.assertRaisesRegex(RunnerError, "no review or delegate runs"):
            resolve_any_report_run(None, self.config_env, other_legacy)

    def test_report_kind_any_two_unclosed_returns_ambiguous_json_and_text_error(self):
        repo = self._make_git_repo("ambigrepo")
        slug = project_slug(repo)
        rv_dir = self._make_run(
            slug,
            "20261215-130000-hr4a1b",
            run_kind="review",
            repo=repo,
            phase="finished",
            symlink_name="latest",
            extra_run={"tab_title": "tab-names"},
            extra_status={
                "started_at": "2026-12-15T12:00:00+00:00",
                "finished_at": "2026-12-15T13:00:00+00:00",
                "closed_at": None,
                "branch": "feat/tab-names",
                "commits": ["111aaa", "222bbb"],
                "tab_title": "tab-names",
            },
        )
        dl_dir = self._make_run(
            slug,
            "20261215-120000-dlg4td",
            run_kind="delegate",
            repo=repo,
            phase="finished",
            symlink_name="latest-delegate",
            extra_run={"scope": None, "merge_base": None, "tab_title": "tab-names"},
            extra_status={
                "started_at": "2026-12-15T11:00:00+00:00",
                "finished_at": "2026-12-15T12:00:00+00:00",
                "closed_at": None,
                "branch": "feat/tab-names",
                "commits": ["333ccc"],
                "tab_title": "tab-names",
            },
        )
        (rv_dir / "report.md").write_text("# Review\n", encoding="utf-8")
        (dl_dir / "report.md").write_text("# Delegate\n", encoding="utf-8")

        # --kind any --json -> exit 0 with ambiguous: True and newest-first candidates
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.config_env, clear=True), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                mock.patch("herdr_review.cli.Herdr") as mock_herdr, \
                redirect_stdout(out), redirect_stderr(err):
            rc = main(["report", "--kind", "any", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(err.getvalue(), "")
        mock_herdr.assert_not_called()
        payload = json.loads(out.getvalue())
        self.assertIs(payload["ambiguous"], True)
        self.assertEqual(len(payload["candidates"]), 2)
        expected_keys = {
            "run_kind", "run_id", "run_dir", "tab_title", "phase",
            "started_at", "finished_at", "closed_at", "branch", "commits_count",
        }
        for c in payload["candidates"]:
            self.assertEqual(set(c), expected_keys)
        self.assertEqual([c["run_kind"] for c in payload["candidates"]], ["review", "delegate"])
        self.assertEqual(payload["candidates"][0]["run_id"], "hr4a1b")
        self.assertEqual(payload["candidates"][0]["run_dir"], str(rv_dir))
        self.assertEqual(payload["candidates"][0]["commits_count"], 2)
        self.assertEqual(payload["candidates"][1]["run_id"], "dlg4td")
        self.assertEqual(payload["candidates"][1]["run_dir"], str(dl_dir))
        self.assertEqual(payload["candidates"][1]["commits_count"], 1)

        # When delegate is newer than review, candidates list sorts delegate first
        st_dl = RunStatus.load(dl_dir)
        st_dl.set("finished_at", "2026-12-15T14:00:00+00:00")
        st_dl.save()
        out_rev = io.StringIO()
        with mock.patch.dict(os.environ, self.config_env, clear=True), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                redirect_stdout(out_rev):
            self.assertEqual(main(["report", "--kind", "any", "--json"]), 0)
        self.assertEqual([c["run_kind"] for c in json.loads(out_rev.getvalue())["candidates"]], ["delegate", "review"])

        # Without --json, or with --artifact / --review (even alongside --json) -> exit 1 + both candidates on stderr
        for argv in (
            ["report", "--kind", "any"],
            ["report", "--kind", "any", "--artifact", "report"],
            ["report", "--kind", "any", "--artifact", "report", "--json"],
            ["report", "--kind", "any", "--review", "codex"],
            ["report", "--kind", "any", "--review", "codex", "--json"],
        ):
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.dict(os.environ, self.config_env, clear=True), \
                        mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                        redirect_stdout(out), redirect_stderr(err):
                    rc = main(argv)
                self.assertEqual(rc, 1)
                self.assertEqual(out.getvalue(), "")
                stderr = err.getvalue()
                for needle in ("review", "hr4a1b", str(rv_dir), "delegate", "dlg4td", str(dl_dir), "--kind review", "--kind delegate", "--run"):
                    self.assertIn(needle, stderr)

    def test_report_kind_any_both_closed_picks_newest_by_activity_timestamp(self):
        repo = self._make_git_repo("closedrepo")
        slug = project_slug(repo)
        rv_dir = self._make_run(
            slug,
            "20261215-100000-hr0001",
            run_kind="review",
            repo=repo,
            phase="finished",
            symlink_name="latest",
            extra_status={
                "started_at": "2026-12-15T10:00:00+00:00",
                "finished_at": "2026-12-15T12:00:00+00:00",
                "closed_at": "2026-12-15T12:05:00+00:00",
            },
        )
        dl_dir = self._make_run(
            slug,
            "20261215-110000-dl0001",
            run_kind="delegate",
            repo=repo,
            phase="finished",
            symlink_name="latest-delegate",
            extra_run={"scope": None, "merge_base": None},
            extra_status={
                "started_at": "2026-12-15T11:00:00+00:00",
                "finished_at": "2026-12-15T13:00:00+00:00",
                "closed_at": "2026-12-15T13:05:00+00:00",
            },
        )
        # 1. Newer finished_at wins (delegate 13:00 > review 12:00)
        self.assertEqual(resolve_any_report_run(None, self.config_env, repo), (dl_dir, []))

        # 2. Aborted run without finished_at uses started_at (review 14:00 > delegate 13:00)
        st_rv = RunStatus.load(rv_dir)
        st_rv.set("phase", "aborted")
        st_rv.set("started_at", "2026-12-15T14:00:00+00:00")
        st_rv.set("finished_at", None)
        st_rv.save()
        self.assertEqual(resolve_any_report_run(None, self.config_env, repo), (rv_dir, []))

        # 3. Tie on finished_at breaks by started_at (delegate started 11:30 > review started 10:00)
        st_rv.set("phase", "finished")
        st_rv.set("started_at", "2026-12-15T10:00:00+00:00")
        st_rv.set("finished_at", "2026-12-15T13:00:00+00:00")
        st_rv.save()
        st_dl = RunStatus.load(dl_dir)
        st_dl.set("started_at", "2026-12-15T11:30:00+00:00")
        st_dl.set("finished_at", "2026-12-15T13:00:00+00:00")
        st_dl.save()
        self.assertEqual(resolve_any_report_run(None, self.config_env, repo), (dl_dir, []))

        # 4. Tie on both finished_at and started_at breaks by status.json mtime
        st_dl.set("started_at", "2026-12-15T10:00:00+00:00")
        st_dl.save()
        os.utime(rv_dir / "status.json", (1_700_002_000, 1_700_002_000))
        os.utime(dl_dir / "status.json", (1_700_001_000, 1_700_001_000))
        self.assertEqual(resolve_any_report_run(None, self.config_env, repo), (rv_dir, []))

        os.utime(dl_dir / "status.json", (1_700_003_000, 1_700_003_000))
        self.assertEqual(resolve_any_report_run(None, self.config_env, repo), (dl_dir, []))

    def test_report_kind_any_explicit_run_and_herdr_review_run_and_bare_report_unchanged(self):
        repo = self._make_git_repo("explicitrepo")
        slug = project_slug(repo)
        rv_dir = self._make_run(
            slug,
            "20261215-100000-hr0001",
            run_kind="review",
            repo=repo,
            phase="finished",
            symlink_name="latest",
            extra_status={"started_at": "2026-12-15T10:00:00+00:00", "finished_at": "2026-12-15T10:30:00+00:00", "closed_at": None},
        )
        dl_dir = self._make_run(
            slug,
            "20261215-120000-dl0001",
            run_kind="delegate",
            repo=repo,
            phase="finished",
            symlink_name="latest-delegate",
            extra_run={"scope": None, "merge_base": None},
            extra_status={"started_at": "2026-12-15T12:00:00+00:00", "finished_at": "2026-12-15T12:30:00+00:00", "closed_at": None},
        )
        dr_dir = self._make_run(
            slug,
            "20261215-130000-dr0001",
            run_kind="design-review",
            repo=repo,
            phase="finished",
            symlink_name="latest-design-review",
            extra_run={"scope": None, "head": None, "merge_base": None},
        )
        (rv_dir / "report.md").write_text("# Review Report\n", encoding="utf-8")
        (dl_dir / "report.md").write_text("# Delegate Report\n", encoding="utf-8")
        (dr_dir / "report.md").write_text("# Design Report\n", encoding="utf-8")

        # Explicit --run with --kind any succeeds for review and delegate, fails for design-review
        for target_dir, expected_text in ((rv_dir, "# Review Report\n"), (dl_dir, "# Delegate Report\n")):
            out = io.StringIO()
            with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(out):
                self.assertEqual(main(["report", "--run", str(target_dir), "--kind", "any"]), 0)
            self.assertEqual(out.getvalue(), expected_text)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(["report", "--run", str(dr_dir), "--kind", "any"]), 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn(f"{dr_dir} is a design-review run, not review or delegate", err.getvalue())

        # HERDR_REVIEW_RUN pointing to review or delegate is honored when no explicit arg is given
        for env_dir, expected_kind in ((rv_dir, "review"), (dl_dir, "delegate")):
            env = {"HERDR_REVIEW_RUN": str(env_dir), "HERDR_REVIEW_CONFIG": str(self.root / "missing.yaml")}
            out = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out):
                self.assertEqual(main(["report", "--kind", "any", "--json"]), 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["run_kind"], expected_kind)
            self.assertEqual(payload["run_dir"], str(env_dir))

        # HERDR_REVIEW_RUN pointing to design-review is NOT honored by --kind any -> falls through to workspace probe
        env_dr = {**self.config_env, "HERDR_REVIEW_RUN": str(dr_dir)}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env_dr, clear=True), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                redirect_stdout(out):
            self.assertEqual(main(["report", "--kind", "any", "--json"]), 0)
        self.assertIs(json.loads(out.getvalue())["ambiguous"], True)

        # Bare `herdr-review report` (no --kind) still resolves review (`latest`) only, even when a newer delegate exists
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.config_env, clear=True), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                redirect_stdout(out):
            self.assertEqual(main(["report", "--json"]), 0)
        bare_payload = json.loads(out.getvalue())
        self.assertNotIn("ambiguous", bare_payload)
        self.assertEqual(bare_payload["run_kind"], "review")
        self.assertEqual(bare_payload["run_dir"], str(rv_dir))

        # Bare `report` still fails when only a delegate exists (no `latest` symlink)
        (self.runs / slug / "latest").unlink()
        err = io.StringIO()
        with mock.patch.dict(os.environ, self.config_env, clear=True), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                redirect_stderr(err):
            self.assertEqual(main(["report"]), 1)
        self.assertIn("no runs", err.getvalue())

    def test_missing_run_json_falls_back_to_status_run_kind(self):
        repo = self._make_git_repo("no-run-json")
        slug = project_slug(repo)
        dl_dir = self._make_run(
            slug,
            "20261215-140000-dl0001",
            run_kind="delegate",
            repo=repo,
            phase="finished",
            symlink_name="latest-delegate",
            extra_status={"mode": "subagent", "closed_at": None},
        )
        st = RunStatus.load(dl_dir)
        st.add_agent("dl0001-codex", role="delegate", profile="codex", kind="codex", state="done", tab="w1:t2", pane="w1:p2")
        (dl_dir / "run.json").unlink()

        dr_dir = self._make_run(
            slug,
            "20261215-140100-dr0001",
            run_kind="design-review",
            repo=repo,
            phase="finished",
            symlink_name="latest-design-review",
        )
        (dr_dir / "run.json").unlink()

        # 1) report --kind any --json discovers delegate without run.json and reports run_kind == "delegate"
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.config_env, clear=True), \
                mock.patch("herdr_review.cli.Path.cwd", return_value=repo), \
                redirect_stdout(out):
            self.assertEqual(main(["report", "--kind", "any", "--json"]), 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["run_kind"], "delegate")
        self.assertEqual(payload["run_dir"], str(dl_dir))

        # 2) status --run <dl_dir> --json reports run_kind == "delegate" and does not crash trying to build DelegateWorkflow
        out_st = io.StringIO()
        with mock.patch.dict(os.environ, self.config_env, clear=True), redirect_stdout(out_st):
            self.assertEqual(main(["status", "--run", str(dl_dir), "--json"]), 0)
        st_payload = json.loads(out_st.getvalue())
        self.assertEqual(st_payload["run_kind"], "delegate")
        self.assertEqual(st_payload["agents"]["dl0001-codex"]["state"], "done")

        # 3) report --run <dr_dir> --kind any is refused as a design-review run even without run.json
        out_dr, err_dr = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(out_dr), redirect_stderr(err_dr):
            self.assertEqual(main(["report", "--run", str(dr_dir), "--kind", "any"]), 1)
        self.assertEqual(out_dr.getvalue(), "")
        self.assertIn(f"{dr_dir} is a design-review run, not review or delegate", err_dr.getvalue())

        # 4) A run whose files name no run_kind stays a review
        legacy_dir = self.runs / slug / "20261215-140200-hr0009"
        legacy_dir.mkdir(parents=True)
        RunStatus.create(legacy_dir, run_id="hr0009", repo=str(repo), phase="finished")
        out_leg = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(out_leg):
            self.assertEqual(main(["report", "--run", str(legacy_dir), "--kind", "any", "--json"]), 0)
        self.assertEqual(json.loads(out_leg.getvalue())["run_kind"], "review")


if __name__ == "__main__":
    unittest.main()
