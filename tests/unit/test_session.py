import json
import random
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from herdr_review import agy
from herdr_review.config import parse_config
from herdr_review.dialogs import AGY_LOGIN_REFUSAL, screen_changed_materially
from herdr_review.gitutil import GitError
from herdr_review.herdr import HerdrResult
from herdr_review.kinds import OPENCODE_CONFIG_NAME, opencode_config
from herdr_review.launch import LaunchOptions, launch
from herdr_review.session import (
    KNOWN_TAB_SUFFIXES,
    MULTI_TAB_TITLE_MAX,
    RUN_KINDS,
    SINGLE_TAB_TITLE_MAX,
    RunKindSpec,
    SessionError,
    atomic_symlink,
    basename_slug,
    check_herdr_env,
    collect_active_tab_labels,
    collect_secrets,
    derive_tab_title,
    disambiguate_tab_title,
    format_tab_label,
    make_logger,
    matches_herdr_session,
    new_run_id,
    profile_spec,
    project_slug,
    resolve_workspace,
    sanitize_tab_title,
    spec_for,
    stage_doc,
    stage_text,
    start_single_tab_agent,
    strip_tab_suffix,
    terminal_owner,
    title_max_len,
    unfinished_run_entries,
    unfinished_runs,
    update_latest_link,
    validate_agy_profiles,
    write_opencode_config,
)
from herdr_review.status import RunStatus
from tests.unit.fakeherdr import FakeHerdr
from tests.unit.test_agy import FakeClock
from tests.unit.test_dialogs import AGY_LOGIN_METHOD, AGY_LOGIN_OAUTH, MCP_MANY


def write_agy_state(run_dir: Path, agent: str, state: dict) -> None:
    path = agy.state_path(run_dir, agent)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")

CODEX_UPDATE_MENU = "Update available · 0.159.2 → 0.160.0\n› 1. Update now (runs installer)\n"
CODEX_UPDATING = "Updating Codex via `installer`...\n==> Downloading Codex CLI\n"
CODEX_UPDATED = "🎉 Update ran successfully! Please restart Codex.\n"
CODEX_TRUST_ON_QUIT = "Trust this folder? Codex can read, edit, and run files here.\n  1. Trust and continue\n› 2. Quit\n"


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def make_repo(parent: Path, name: str = "demo") -> Path:
    repo = parent / name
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


class SessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_spec_for_defaults_legacy_runs_to_review_and_exposes_all_three_kinds(self):
        self.assertEqual(set(RUN_KINDS), {"review", "design-review", "delegate"})
        for legacy in (None, {}, {"run_kind": None}, "review"):
            with self.subTest(legacy=legacy):
                self.assertEqual(spec_for(legacy), RUN_KINDS["review"])

        rev = spec_for("review")
        self.assertIsInstance(rev, RunKindSpec)
        self.assertEqual((rev.kind, rev.id_prefix, rev.tab_prefix, rev.latest_name), ("review", "hr", "rv", "latest"))
        self.assertEqual(rev.phases, ("starting", "reviewing", "aggregating", "fixing", "disputed", "finished", "aborted"))
        self.assertEqual(rev.closable_phases, ("finished", "aborted"))
        self.assertFalse(rev.interactive_opencode)
        self.assertTrue(rev.auto_close_allowed)

        dr = spec_for({"run_kind": "design-review"})
        self.assertEqual((dr.kind, dr.id_prefix, dr.tab_prefix, dr.latest_name),
                         ("design-review", "dr", "dr", "latest-design-review"))
        self.assertEqual(dr.phases, ("starting", "reviewing", "aggregating", "disputed", "finished", "aborted"))
        self.assertEqual(dr.closable_phases, ("finished", "aborted"))
        self.assertFalse(dr.interactive_opencode)
        self.assertTrue(dr.auto_close_allowed)

        dl = spec_for("delegate")
        self.assertEqual((dl.kind, dl.id_prefix, dl.tab_prefix, dl.latest_name),
                         ("delegate", "dl", "dl", "latest-delegate"))
        self.assertEqual(dl.phases, ("starting", "delegated", "finished", "failed", "aborted"))
        self.assertEqual(dl.closable_phases, ("finished", "failed", "aborted"))
        self.assertTrue(dl.interactive_opencode)
        self.assertFalse(dl.auto_close_allowed)

        with self.assertRaises(SessionError):
            spec_for("unknown-kind")
        with self.assertRaises(SessionError):
            spec_for({"run_kind": "unknown-kind"})

    def test_resolve_workspace_refuses_home_and_root_outside_git(self):
        users_dir = self.root / "users"
        fake_home = users_dir / "fake-home"
        fake_home.mkdir(parents=True)
        environ = {"HOME": str(fake_home)}

        # Unsafe roots outside git (explicit set, ancestors of $HOME, and top-level dirs) are refused.
        with mock.patch("herdr_review.session.gitutil.try_repo_root", return_value=None):
            for unsafe in (
                fake_home,
                users_dir,
                self.root,
                Path("/"),
                Path("/tmp"),
                Path("/var"),
                Path("/etc"),
                Path("/usr"),
                Path("/opt"),
                Path("/srv"),
            ):
                with self.subTest(unsafe=str(unsafe)):
                    with self.assertRaisesRegex(SessionError, "refusing to run outside git"):
                        resolve_workspace(unsafe, require_git=False, environ=environ)

            # allow_unsafe_root=True permits status/close lookup in those directories.
            for allowed in (fake_home, users_dir, Path("/"), Path("/tmp"), Path("/opt")):
                with self.subTest(allowed=str(allowed)):
                    workdir, is_git = resolve_workspace(allowed, require_git=False, allow_unsafe_root=True, environ=environ)
                    self.assertEqual(workdir, allowed.resolve())
                    self.assertFalse(is_git)

        # Real non-git nested project directory (including under $HOME) succeeds with is_git=False.
        for project in (self.root / "greenfield-app", fake_home / "project"):
            with self.subTest(project=str(project)):
                project.mkdir()
                workdir, is_git = resolve_workspace(project, require_git=False, environ=environ)
                self.assertEqual(workdir, project.resolve())
                self.assertFalse(is_git)

        # require_git=True still refuses a non-git directory.
        with self.assertRaisesRegex(SessionError, "not inside a git repository"):
            resolve_workspace(project, require_git=True, environ=environ)

        # Real git repository succeeds with is_git=True and returns the repo root.
        repo = make_repo(self.root)
        sub = repo / "nested"
        sub.mkdir()
        workdir, is_git = resolve_workspace(sub, require_git=False, environ=environ)
        self.assertEqual(workdir, repo.resolve())
        self.assertTrue(is_git)

    def test_resolve_workspace_propagates_real_git_error_when_non_git_allowed(self):
        project = self.root / "dubious-repo"
        project.mkdir()
        with mock.patch("herdr_review.session.gitutil.try_repo_root", side_effect=GitError("fatal: detected dubious ownership")):
            with self.assertRaisesRegex(SessionError, "dubious ownership"):
                resolve_workspace(project, require_git=False)
            with self.assertRaisesRegex(SessionError, "dubious ownership"):
                resolve_workspace(project, require_git=False, allow_unsafe_root=True)

    def test_stage_doc_keeps_in_repo_path_and_copies_external_by_role(self):
        workdir = self.root / "work"
        workdir.mkdir()
        run_dir = self.root / "run"
        run_dir.mkdir(mode=0o700)

        # In-repo file stays at its resolved path without copying.
        in_repo = workdir / "docs" / "spec.md"
        in_repo.parent.mkdir()
        in_repo.write_text("# Spec\n", encoding="utf-8")
        path, staged = stage_doc(in_repo, "design", workdir, run_dir)
        self.assertEqual(path, in_repo.resolve())
        self.assertFalse(staged)
        self.assertFalse((run_dir / "docs").exists())

        # External .md file is copied to <run_dir>/docs/design.md with mode 0o600.
        ext_design = self.root / "external" / "my-spec.md"
        ext_design.parent.mkdir()
        ext_design.write_text("# External Design\n", encoding="utf-8")
        copy_path, staged = stage_doc(ext_design, "design", workdir, run_dir)
        self.assertTrue(staged)
        self.assertEqual(copy_path, run_dir / "docs" / "design.md")
        self.assertEqual(copy_path.read_text(encoding="utf-8"), "# External Design\n")
        self.assertEqual(stat.S_IMODE(copy_path.stat().st_mode), 0o600)

        # Re-staging the already-staged file does not truncate its content.
        copy_again, staged_again = stage_doc(copy_path, "design", workdir, run_dir)
        self.assertTrue(staged_again)
        self.assertEqual(copy_again, copy_path)
        self.assertEqual(copy_again.read_text(encoding="utf-8"), "# External Design\n")

        # External non-.md suffix is preserved; missing suffix defaults to .md.
        ext_txt = self.root / "external" / "notes.txt"
        ext_txt.write_text("notes\n", encoding="utf-8")
        txt_copy, staged = stage_doc(ext_txt, "notes", workdir, run_dir)
        self.assertTrue(staged)
        self.assertEqual(txt_copy, run_dir / "docs" / "notes.txt")

        ext_no_ext = self.root / "external" / "PLAN"
        ext_no_ext.write_text("steps\n", encoding="utf-8")
        plan_copy, staged = stage_doc(ext_no_ext, "plan", workdir, run_dir)
        self.assertTrue(staged)
        self.assertEqual(plan_copy, run_dir / "docs" / "plan.md")

        # Missing source and unknown ~user raise SessionError.
        with self.assertRaises(SessionError):
            stage_doc(self.root / "external" / "missing.md", "context", workdir, run_dir)
        with self.assertRaises(SessionError):
            stage_doc(Path("~nosuchuser_herdr_review/doc.md"), "design", workdir, run_dir)

        # stage_text writes UTF-8 with mode 0o600 and refuses path traversal outside run_dir.
        written = stage_text("short notes\n", run_dir, "docs/context.md")
        self.assertEqual(written, run_dir / "docs" / "context.md")
        self.assertEqual(written.read_text(encoding="utf-8"), "short notes\n")
        self.assertEqual(stat.S_IMODE(written.stat().st_mode), 0o600)

        with self.assertRaises(SessionError):
            stage_text("bad", run_dir, "../escape.md")

    def test_atomic_symlink_replaces_existing_link_atomically(self):
        project_dir = self.root / "runs" / "proj-123456"
        r1 = project_dir / "20261203-100000-hr0001"
        r2 = project_dir / "20261203-100100-hr0002"
        d1 = project_dir / "20261203-100200-dr0001"
        d2 = project_dir / "20261203-100300-dr0002"
        l1 = project_dir / "20261203-100400-dl0001"
        for d in (r1, r2, d1, d2, l1):
            d.mkdir(parents=True)

        self.assertIsNone(update_latest_link(project_dir, r1, "review"))
        self.assertEqual((project_dir / "latest").resolve(), r1.resolve())
        self.assertFalse((project_dir / "latest-design-review").exists())
        self.assertFalse((project_dir / "latest-delegate").exists())

        self.assertIsNone(update_latest_link(project_dir, d1, "design-review"))
        self.assertEqual((project_dir / "latest").resolve(), r1.resolve())
        self.assertEqual((project_dir / "latest-design-review").resolve(), d1.resolve())
        self.assertFalse((project_dir / "latest-delegate").exists())

        self.assertIsNone(update_latest_link(project_dir, l1, "delegate"))
        self.assertEqual((project_dir / "latest").resolve(), r1.resolve())
        self.assertEqual((project_dir / "latest-design-review").resolve(), d1.resolve())
        self.assertEqual((project_dir / "latest-delegate").resolve(), l1.resolve())

        # Replace existing links atomically without leaving temporary files behind.
        self.assertIsNone(update_latest_link(project_dir, r2, "review"))
        self.assertIsNone(update_latest_link(project_dir, d2, "design-review"))
        self.assertEqual((project_dir / "latest").resolve(), r2.resolve())
        self.assertEqual((project_dir / "latest-design-review").resolve(), d2.resolve())
        self.assertEqual((project_dir / "latest-delegate").resolve(), l1.resolve())
        self.assertEqual(list(project_dir.glob("*.tmp")), [])

        # atomic_symlink cleans up its temporary link when os.replace fails.
        with mock.patch("herdr_review.session.os.replace", side_effect=OSError("boom")):
            warn = update_latest_link(project_dir, r1, "review")
        self.assertIsNotNone(warn)
        self.assertIn("cannot update", warn)
        self.assertEqual((project_dir / "latest").resolve(), r2.resolve())
        self.assertEqual(list(project_dir.glob("*.tmp")), [])

    def test_unfinished_runs_worded_per_kind_and_skips_failed_delegate(self):
        project_dir = self.root / "runs" / "proj-abcdef"
        entries = [
            ("01-rev-active", "review", "reviewing"),
            ("02-rev-legacy", None, "disputed"),
            ("03-rev-done", "review", "finished"),
            ("04-rev-aborted", "review", "aborted"),
            ("05-dr-active", "design-review", "aggregating"),
            ("06-dr-done", "design-review", "finished"),
            ("07-dr-aborted", "design-review", "aborted"),
            ("08-dl-active", "delegate", "delegated"),
            ("09-dl-done", "delegate", "finished"),
            ("10-dl-failed", "delegate", "failed"),
            ("11-dl-aborted", "delegate", "aborted"),
        ]
        for name, kind, phase in entries:
            d = project_dir / name
            d.mkdir(parents=True)
            (d / "status.json").write_text(json.dumps({"agents": {}, "phase": phase}), encoding="utf-8")
            if kind is not None:
                (d / "run.json").write_text(json.dumps({"run_kind": kind}), encoding="utf-8")
        # Symlinks such as latest* must be ignored.
        atomic_symlink(project_dir / "latest", "01-rev-active")
        atomic_symlink(project_dir / "latest-design-review", "05-dr-active")
        atomic_symlink(project_dir / "latest-delegate", "08-dl-active")

        warnings = unfinished_runs(project_dir)
        self.assertEqual(len(warnings), 4)
        by_name = {name: next(w for w in warnings if name in w) for name in ("01-rev-active", "02-rev-legacy", "05-dr-active", "08-dl-active")}
        # Terminal phases (including failed delegate) do not warn.
        for skipped in ("03-rev-done", "04-rev-aborted", "06-dr-done", "07-dr-aborted", "09-dl-done", "10-dl-failed", "11-dl-aborted"):
            self.assertFalse(any(skipped in w for w in warnings), f"unexpected warning for {skipped}: {warnings}")
        # Distinct wordings per kind, legacy matches review wording.
        prefixes = {k: by_name[n].split(n)[0] for k, n in (("review", "01-rev-active"), ("legacy", "02-rev-legacy"),
                                                            ("design-review", "05-dr-active"), ("delegate", "08-dl-active"))}
        self.assertEqual(prefixes["review"], prefixes["legacy"])
        self.assertEqual(len({prefixes["review"], prefixes["design-review"], prefixes["delegate"]}), 3)
        self.assertIn("not finished", by_name["01-rev-active"])
        self.assertIn("design-review", by_name["05-dr-active"])
        self.assertIn("delegat", by_name["08-dl-active"].lower())

    def test_start_single_tab_agent_refuses_codex_update_screen_without_prompting(self):
        cases = (
            ("mcp_check update menu", False, CODEX_UPDATE_MENU, None, "shows a startup update screen"),
            ("mcp_check installer", False, CODEX_UPDATING, None, "is running or finished a startup update"),
            ("mcp_check updated needs restart", False, CODEX_UPDATED, None, "is running or finished a startup update"),
            ("agent_not_ready directly on update menu", True, CODEX_UPDATE_MENU, None, "shows a startup update screen"),
            ("agent_not_ready trust then update menu", True, CODEX_TRUST_ON_QUIT, [CODEX_UPDATE_MENU], "shows a startup update screen"),
        )
        for idx, (label, not_ready, initial_screen, after_wait, expected_phrase) in enumerate(cases):
            with self.subTest(case=label):
                run_dir = self.root / f"codex-{idx}"
                run_dir.mkdir(mode=0o700)
                status = RunStatus.create(run_dir, run_id="dl0001", repo=str(self.root))
                herdr = FakeHerdr()
                agent_name = "dl0001-codex"
                if not_ready:
                    herdr.start_errors[agent_name] = ("agent_not_ready", "blocked during startup")
                herdr.screens[agent_name] = initial_screen
                if after_wait is not None:
                    herdr.screens_after_wait[agent_name] = list(after_wait)
                recorded: list[tuple[str, str]] = []
                spec = {"name": agent_name, "profile": "codex", "kind": "codex", "args": ["-m", "gpt-5.5"], "env_keys": []}

                with self.assertRaises(SessionError) as ctx:
                    start_single_tab_agent(
                        herdr=herdr,
                        status=status,
                        run_dir=run_dir,
                        workspace_id="w1",
                        workdir=self.root,
                        spec=spec,
                        tab_label="dl-dl0001: codex",
                        env={},
                        prompt_text="Read handoff.md",
                        role_label="delegate",
                        log=lambda _: None,
                        on_tab_created=lambda t, p, tid: recorded.append((t, p)),
                    )

                msg = str(ctx.exception)
                self.assertIn("Codex", msg)
                self.assertIn(expected_phrase, msg)
                self.assertIn("w1:t2", msg)
                self.assertIn(f"Run directory: {run_dir}", msg)
                self.assertEqual(recorded, [("w1:t2", "w1:p2")])
                self.assertEqual(herdr.calls_named("agent_prompt"), [])
                self.assertEqual(herdr.calls_named("tab_close"), [])
                disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
                self.assertEqual(disk["phase"], "aborted")
                self.assertEqual(disk["abort_reason"], msg)

    def test_start_single_tab_agent_rechecks_screen_before_stalled_prompt_retry(self):
        mcp_dialog = (
            "2 new MCP servers found in this project:\n"
            "  • atlassian\n"
            "  • context7\n"
            "❯ 1. Use all project MCP servers\n"
            "  2. Continue without\n"
        )
        blocked_cases = (
            ("claude MCP dialog", "claude", "claude", ["idle\n", mcp_dialog], "a dialog the runner never answers"),
            ("codex update menu", "codex", "codex", ["idle\n", CODEX_UPDATE_MENU], "Codex shows a startup update screen"),
            ("codex updating", "codex", "codex", ["idle\n", CODEX_UPDATING], "Codex is running or finished a startup update"),
            ("unreadable screen", "claude", "claude", ["idle\n", None, None], "the screen could not be read to check for a dialog"),
        )
        for idx, (label, profile, kind, reads, expected_phrase) in enumerate(blocked_cases):
            with self.subTest(case=label):
                run_dir = self.root / f"retry-block-{idx}"
                run_dir.mkdir(mode=0o700)
                status = RunStatus.create(run_dir, run_id="dl0001", repo=str(self.root))
                herdr = FakeHerdr()
                agent_name = f"dl0001-{profile}"
                herdr.reads[agent_name] = list(reads)
                herdr.prompt_errors[agent_name] = ("agent_prompt_stalled", "no activity")
                spec = {"name": agent_name, "profile": profile, "kind": kind, "args": [], "env_keys": []}

                logs: list[str] = []
                with self.assertRaises(SessionError) as ctx:
                    start_single_tab_agent(
                        herdr=herdr,
                        status=status,
                        run_dir=run_dir,
                        workspace_id="w1",
                        workdir=self.root,
                        spec=spec,
                        tab_label=f"dl-dl0001: {profile}",
                        env={},
                        prompt_text="Read handoff.md",
                        role_label="delegate",
                        log=logs.append,
                        on_tab_created=lambda t, p, tid: None,
                    )

                msg = str(ctx.exception)
                self.assertIn(expected_phrase, msg)
                self.assertIn("no second prompt was sent", msg)
                self.assertIn("w1:t2", msg)
                self.assertIn(f"Run directory: {run_dir}", msg)
                self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)
                self.assertEqual(herdr.calls_named("tab_close"), [])
                self.assertIn("delegate prompt stalled; checking screen before retry", logs)
                self.assertFalse(any("retrying once" in line for line in logs), logs)
                disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
                self.assertEqual(disk["phase"], "aborted")
                self.assertEqual(disk["abort_reason"], msg)

        # (d) Clean screen still gets exactly one second prompt and succeeds.
        clean_dir = self.root / "retry-clean"
        clean_dir.mkdir(mode=0o700)
        clean_status = RunStatus.create(clean_dir, run_id="dl0002", repo=str(self.root))
        herdr_clean = FakeHerdr()
        herdr_clean.reads["dl0002-codex"] = ["idle\n", "idle\n"]
        herdr_clean.prompt_errors["dl0002-codex"] = ("agent_prompt_stalled", "no activity")
        spec_clean = {"name": "dl0002-codex", "profile": "codex", "kind": "codex", "args": [], "env_keys": []}
        clean_logs: list[str] = []
        tab_id, pane_id = start_single_tab_agent(
            herdr=herdr_clean,
            status=clean_status,
            run_dir=clean_dir,
            workspace_id="w1",
            workdir=self.root,
            spec=spec_clean,
            tab_label="dl-dl0002: codex",
            env={},
            prompt_text="Read handoff.md",
            role_label="delegate",
            log=clean_logs.append,
            on_tab_created=lambda t, p, tid: None,
        )
        self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
        self.assertEqual(len(herdr_clean.calls_named("agent_prompt")), 2)
        self.assertIn("delegate prompt stalled; checking screen before retry", clean_logs)
        self.assertIn("delegate prompt stalled, retrying once", clean_logs)
        self.assertEqual(json.loads((clean_dir / "status.json").read_text(encoding="utf-8"))["phase"], "starting")

    def test_start_single_tab_agent_refuses_agy_login_screens_without_prompting(self):
        cases = (
            ("mcp_check login method", False, AGY_LOGIN_METHOD),
            ("mcp_check oauth", False, AGY_LOGIN_OAUTH),
            ("agent_not_ready login method", True, AGY_LOGIN_METHOD),
            ("agent_not_ready oauth", True, AGY_LOGIN_OAUTH),
        )
        for idx, (label, not_ready, screen) in enumerate(cases):
            with self.subTest(case=label):
                run_dir = self.root / f"agy-login-{idx}"
                run_dir.mkdir(mode=0o700)
                status = RunStatus.create(run_dir, run_id="dl0001", repo=str(self.root))
                herdr = FakeHerdr()
                agent_name = "dl0001-agy"
                if not_ready:
                    herdr.start_errors[agent_name] = ("agent_not_ready", "blocked during startup")
                herdr.screens[agent_name] = screen
                spec = {"name": agent_name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}

                clock = FakeClock()
                with self.assertRaises(SessionError) as ctx:
                    start_single_tab_agent(
                        herdr=herdr,
                        status=status,
                        run_dir=run_dir,
                        workspace_id="w1",
                        workdir=self.root,
                        spec=spec,
                        tab_label="dl-dl0001: agy",
                        env={},
                        prompt_text="Read handoff.md",
                        role_label="delegate",
                        log=lambda _: None,
                        on_tab_created=lambda t, p, tid: None,
                        clock=clock,
                        sleep=clock.sleep,
                    )

                msg = str(ctx.exception)
                self.assertIn(AGY_LOGIN_REFUSAL, msg)
                self.assertIn("w1:t2", msg)
                self.assertEqual(herdr.calls_named("agent_prompt"), [])
                self.assertEqual(herdr.calls_named("agent_send_keys"), [])
                self.assertEqual(herdr.calls_named("tab_close"), [])
                disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
                self.assertEqual(disk["phase"], "aborted")

    def test_start_single_tab_agent_aborts_retry_when_screen_changes_materially(self):
        # 1) agy-login Screen #2 appearing after stall -> refused via again.refusal
        run_dir = self.root / "retry-agy-oauth"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0001", repo=str(self.root))
        herdr = FakeHerdr()
        herdr.reads["dl0001-agy"] = ["idle\n", AGY_LOGIN_OAUTH]
        herdr.prompt_errors["dl0001-agy"] = ("agent_prompt_stalled", "no activity")
        spec = {"name": "dl0001-agy", "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
        oauth_logs: list[str] = []
        clock_oauth = FakeClock()
        with self.assertRaises(SessionError) as ctx:
            start_single_tab_agent(
                herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                spec=spec, tab_label="dl-dl0001: agy", env={}, prompt_text="Read handoff.md",
                role_label="delegate", log=oauth_logs.append, on_tab_created=lambda t, p, tid: None,
                clock=clock_oauth, sleep=clock_oauth.sleep,
            )
        self.assertIn(AGY_LOGIN_REFUSAL, str(ctx.exception))
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)
        self.assertIn("delegate prompt stalled; checking screen before retry", oauth_logs)
        self.assertFalse(any("retrying once" in line for line in oauth_logs), oauth_logs)
        self.assertEqual(json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["phase"], "aborted")

        # 2) Unknown wizard transition after stall -> aborted without second prompt
        wizard_dir = self.root / "retry-wizard"
        wizard_dir.mkdir(mode=0o700)
        wizard_status = RunStatus.create(wizard_dir, run_id="dl0002", repo=str(self.root))
        herdr_w = FakeHerdr()
        herdr_w.reads["dl0002-agy"] = ["Step 1\n> Option A\nOption B\n", "Enter token:\ntoken...\n"]
        herdr_w.prompt_errors["dl0002-agy"] = ("agent_prompt_stalled", "no activity")
        spec_w = {"name": "dl0002-agy", "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
        wizard_logs: list[str] = []
        clock_w = FakeClock()
        with self.assertRaises(SessionError) as ctx:
            start_single_tab_agent(
                herdr=herdr_w, status=wizard_status, run_dir=wizard_dir, workspace_id="w1", workdir=self.root,
                spec=spec_w, tab_label="dl-dl0002: agy", env={}, prompt_text="Read handoff.md",
                role_label="delegate", log=wizard_logs.append, on_tab_created=lambda t, p, tid: None,
                clock=clock_w, sleep=clock_w.sleep,
            )
        msg = str(ctx.exception)
        self.assertIn("screen changed unexpectedly", msg)
        self.assertIn("the agent may already be working on the prompt", msg)
        self.assertIn("no second prompt was sent", msg)
        self.assertIn("check it before relaunching", msg)
        self.assertEqual(len(herdr_w.calls_named("agent_prompt")), 1)
        self.assertIn("delegate prompt stalled; checking screen before retry", wizard_logs)
        self.assertFalse(any("retrying once" in line for line in wizard_logs), wizard_logs)
        self.assertEqual(json.loads((wizard_dir / "status.json").read_text(encoding="utf-8"))["phase"], "aborted")

        # 3) Healthy agy async 2-line Auto mode update after stall -> retries once and succeeds
        ok_dir = self.root / "retry-agy-auto-update"
        ok_dir.mkdir(mode=0o700)
        ok_status = RunStatus.create(ok_dir, run_id="dl0003", repo=str(self.root))
        herdr_ok = FakeHerdr()
        before = "Antigravity CLI 1.5.25\nuser@example.com · Pro\n/repo\n>\nbranch | model | 100%\n"
        after = "Antigravity CLI 1.5.25\nuser@example.com · Pro\n/repo\n> Auto mode: on\nbranch | model | • auto | 100%\n"
        herdr_ok.reads["dl0003-agy"] = [before, after]
        herdr_ok.prompt_errors["dl0003-agy"] = ("agent_prompt_stalled", "no activity")
        spec_ok = {"name": "dl0003-agy", "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
        ok_logs: list[str] = []
        clock_ok = FakeClock()
        tab_id, pane_id = start_single_tab_agent(
            herdr=herdr_ok, status=ok_status, run_dir=ok_dir, workspace_id="w1", workdir=self.root,
            spec=spec_ok, tab_label="dl-dl0003: agy", env={}, prompt_text="Read handoff.md",
            role_label="delegate", log=ok_logs.append, on_tab_created=lambda t, p, tid: None,
            clock=clock_ok, sleep=clock_ok.sleep,
        )
        self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
        self.assertEqual(len(herdr_ok.calls_named("agent_prompt")), 2)
        self.assertIn("delegate prompt stalled; checking screen before retry", ok_logs)
        self.assertIn("delegate prompt stalled, retrying once", ok_logs)

    def test_start_single_tab_agent_scopes_dialogs_by_agent_kind(self):
        for idx, (kind, screen) in enumerate((("codex", MCP_MANY), ("claude", AGY_LOGIN_METHOD))):
            with self.subTest(kind=kind):
                run_dir = self.root / f"scope-kind-{idx}"
                run_dir.mkdir(mode=0o700)
                status = RunStatus.create(run_dir, run_id=f"dl000{idx}", repo=str(self.root))
                herdr = FakeHerdr()
                name = f"dl000{idx}-{kind}"
                herdr.screens[name] = screen
                spec = {"name": name, "profile": kind, "kind": kind, "args": [], "env_keys": []}
                tab_id, pane_id = start_single_tab_agent(
                    herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                    spec=spec, tab_label=f"dl: {kind}", env={}, prompt_text="Read handoff.md",
                    role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                )
                self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
                self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)

    def test_check_herdr_env_validates_env_server_and_runner(self):
        herdr = FakeHerdr()
        runner = self.root / "herdr-review"
        runner.write_text("#!/bin/sh\n", encoding="utf-8")

        with self.assertRaisesRegex(SessionError, "HERDR_ENV"):
            check_herdr_env(herdr, {}, runner)
        with self.assertRaisesRegex(SessionError, "HERDR_WORKSPACE_ID"):
            check_herdr_env(herdr, {"HERDR_ENV": "1"}, runner)
        herdr.server_running = False
        with self.assertRaisesRegex(SessionError, "herdr server is not running"):
            check_herdr_env(herdr, {"HERDR_ENV": "1", "HERDR_WORKSPACE_ID": "w1"}, runner)
        herdr.server_running = True
        with self.assertRaisesRegex(SessionError, "runner not found"):
            check_herdr_env(herdr, {"HERDR_ENV": "1", "HERDR_WORKSPACE_ID": "w1"}, self.root / "missing")
        self.assertEqual(check_herdr_env(herdr, {"HERDR_ENV": "1", "HERDR_WORKSPACE_ID": "w7"}, runner), "w7")

    def test_new_run_id_slugs_secrets_logger_and_profile_helpers(self):
        self.assertRegex(new_run_id(), r"^hr[a-z0-9]{4}$")
        self.assertRegex(new_run_id("dr", random.Random(1)), r"^dr[a-z0-9]{4}$")
        self.assertEqual(new_run_id("dl", random.Random(42)), new_run_id("dl", random.Random(42)))
        self.assertEqual(basename_slug(Path("/x/My Project")), "my-project")
        self.assertEqual(basename_slug(Path("/")), "repo")
        self.assertRegex(project_slug(Path("/x/My Project")), r"^my-project-[0-9a-f]{6}$")

        raw = {
            "profiles": {
                "claude": {"kind": "claude", "args": ["--model", "opus"], "env": {"ANTHROPIC_AUTH_TOKEN": "Bearer ${RAW_TOKEN}", "ANTHROPIC_MODEL": "opus"}},
                "agy-bad": {"kind": "agy", "args": ["--settings", "no-such-file.json"]},
                "op": {"kind": "opencode", "args": []},
            },
        }
        environ = {"RAW_TOKEN": "raw-secret-123"}
        cfg = parse_config(raw, environ)
        secrets = collect_secrets(cfg, environ)
        self.assertIn("Bearer raw-secret-123", secrets)
        self.assertIn("raw-secret-123", secrets)
        self.assertNotIn("opus", secrets)

        spec = profile_spec(cfg, "op", "dr0001-op", self.root / "runs", self.root)
        self.assertEqual(spec, {"name": "dr0001-op", "profile": "op", "kind": "opencode", "args": ["--standalone"], "env_keys": []})

        with self.assertRaisesRegex(SessionError, "profile 'agy-bad'"):
            validate_agy_profiles(cfg, ["claude", "agy-bad"], self.root, self.root)

        log_path = self.root / "runner.log"
        log = make_logger(log_path, "delegate")
        log("started worker")
        self.assertIn(" delegate: started worker\n", log_path.read_text(encoding="utf-8"))

    def test_write_opencode_config_respects_interactive_flag(self):
        run_non = self.root / "run-non"
        run_non.mkdir()
        write_opencode_config(run_non, [{"kind": "claude"}])
        self.assertFalse((run_non / OPENCODE_CONFIG_NAME).exists())

        write_opencode_config(run_non, [{"kind": "opencode"}], interactive=False)
        self.assertEqual(json.loads((run_non / OPENCODE_CONFIG_NAME).read_text(encoding="utf-8")), opencode_config(run_non, interactive=False))

        run_int = self.root / "run-int"
        run_int.mkdir()
        write_opencode_config(run_int, [{"kind": "opencode"}], interactive=True)
        self.assertEqual(json.loads((run_int / OPENCODE_CONFIG_NAME).read_text(encoding="utf-8")), opencode_config(run_int, interactive=True))

    def test_launch_records_run_kind_and_is_git_in_run_json(self):
        repo = make_repo(self.root, "RepoOne")
        raw = {
            "profiles": {
                "claude": {"kind": "claude", "args": ["--model", "opus"]},
                "codex": {"kind": "codex", "args": ["-m", "gpt-5.5"]},
            },
            "presets": {"default": {"reviewers": ["claude", "codex"], "orchestrator": "claude", "fixer": "codex"}},
        }
        cfg = parse_config(raw, {})
        cfg.settings.runs_dir = self.root / "runs"
        runner = self.root / "bin" / "herdr-review"
        runner.parent.mkdir()
        runner.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        res = launch(
            LaunchOptions(),
            cfg,
            FakeHerdr(),
            {"HERDR_ENV": "1", "HERDR_WORKSPACE_ID": "w1"},
            repo,
            runner,
            which=lambda k: f"/usr/bin/{k}",
            run_id="hrkind",
        )
        run_json = json.loads((Path(res["run_dir"]) / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_json["run_kind"], "review")
        self.assertIs(run_json["is_git"], True)

    def test_sanitize_tab_title_rules(self):
        self.assertEqual(SINGLE_TAB_TITLE_MAX, 24)
        self.assertEqual(MULTI_TAB_TITLE_MAX, 18)
        self.assertEqual(KNOWN_TAB_SUFFIXES, ("", " ⏳", " ✓", " ✗", " ❓"))

        for bad in (None, "", "   ", "------", ":::...", "⏳✓✗❓\ufe0f", "\x00\x07\n\r\t\x7f"):
            with self.subTest(bad=bad):
                self.assertIsNone(sanitize_tab_title(bad, max_len=24))
        self.assertIsNone(sanitize_tab_title("valid", max_len=0))

        self.assertEqual(sanitize_tab_title("feat: auth\tretry\nnow\x1b", max_len=24), "feat auth retry now")
        self.assertEqual(sanitize_tab_title("tab-names ⏳ ✓\ufe0f ✗ ❓", max_len=24), "tab-names")
        self.assertEqual(sanitize_tab_title("  a:b   c  ", max_len=24), "a b c")
        self.assertEqual(sanitize_tab_title("имена вкладок", max_len=24), "имена вкладок")

        # Word/hyphen boundary trim when >= 60% of max_len is preserved.
        self.assertEqual(sanitize_tab_title("tab-names-and-universal-done", max_len=18), "tab-names-and")
        self.assertEqual(sanitize_tab_title("one-two-three-four-five", max_len=18), "one-two-three-four")
        self.assertEqual(sanitize_tab_title("hello world, something extra", max_len=18), "hello world")
        self.assertEqual(sanitize_tab_title("имена вкладок для делегирования", max_len=18), "имена вкладок для")

        # Boundary < 60% falls back to hard-cut without trailing punctuation/hyphens.
        self.assertEqual(sanitize_tab_title("x-superlongunbrokenidentifier", max_len=18), "x-superlongunbroke")
        self.assertEqual(sanitize_tab_title("a-bcdefghijklmnop,rest", max_len=18), "a-bcdefghijklmnop")
        self.assertIsNone(sanitize_tab_title("------------------extra", max_len=18))

    def test_derive_tab_title_fallback_orders_and_filters(self):
        self.assertEqual(title_max_len("delegate"), 24)
        self.assertEqual(title_max_len("delegate", multi_model=False), 24)
        self.assertEqual(title_max_len("design-review", multi_model=False), 24)
        self.assertEqual(title_max_len("design-review", multi_model=True), 18)
        self.assertEqual(title_max_len("review", multi_model=True), 18)
        self.assertEqual(title_max_len("review", multi_model=False), 18)

        # delegate: explicit -> plan stem -> design stem -> branch -> workdir name -> run_id
        self.assertEqual(
            derive_tab_title("delegate", explicit_title="auth: retry", plan_path="2026-12-15-tab-names-plan.md",
                             workdir=Path("/opt/app"), run_id="dl0001", multi_model=False),
            "auth retry",
        )
        self.assertEqual(
            derive_tab_title("delegate", plan_path="docs/2026-12-15-tab-names-plan.md",
                             workdir=Path("/opt/app"), run_id="dl0001", multi_model=False),
            "tab-names",
        )
        self.assertEqual(
            derive_tab_title("delegate", plan_path="2026-12-15-auth-retry-implementation-plan.md",
                             workdir=Path("/opt/app"), run_id="dl0001", multi_model=False),
            "auth-retry",
        )
        # Skips generic plan.md and herdr-review-draft-*, falls back to design stem.
        self.assertEqual(
            derive_tab_title("delegate", plan_path="plan.md", design_path="20261215-oauth-flow-design.md",
                             workdir=Path("/opt/app"), run_id="dl0001", multi_model=False),
            "oauth-flow",
        )
        self.assertEqual(
            derive_tab_title("delegate", plan_path="herdr-review-draft-abc123.md",
                             design_path="design.md", branch="feat/login-retry",
                             workdir=Path("/opt/app"), run_id="dl0001", multi_model=False),
            "login-retry",
        )
        self.assertEqual(
            derive_tab_title("delegate", branch="fix/api/timeout",
                             workdir=Path("/opt/app"), run_id="dl0001", multi_model=False),
            "api-timeout",
        )
        # Skips generic branches and preserves Cyrillic workdir name instead of "------".
        for generic_branch in ("master", "main", "develop", "dev", "HEAD"):
            with self.subTest(branch=generic_branch):
                self.assertEqual(
                    derive_tab_title("delegate", branch=generic_branch,
                                     workdir=Path("/opt/проект-ебп"), run_id="dl0001", multi_model=False),
                    "проект-ебп",
                )
        # Falls back to run_id when workdir name has no alphanumeric chars.
        self.assertEqual(
            derive_tab_title("delegate", branch="main", workdir=Path("/opt/---"), run_id="dl0001", multi_model=False),
            "dl0001",
        )

        # design-review: design -> plan -> draft (skipping herdr-review-draft-*) -> branch -> workdir -> run_id,
        # and uses 24 vs 18 length cap.
        self.assertEqual(
            derive_tab_title("design-review", design_path="design.md",
                             plan_path="2026-12-15-billing-api-plan.md",
                             draft_path="2026-12-15-cache-invalidation-draft.md",
                             branch="feat/ignored", workdir=Path("/opt/my-service"), run_id="dr0001", multi_model=False),
            "billing-api",
        )
        self.assertEqual(
            derive_tab_title("design-review", design_path="design.md", plan_path="plan.md",
                             draft_path="2026-12-15-cache-invalidation-draft.md",
                             branch="feat/ignored", workdir=Path("/opt/my-service"), run_id="dr0001", multi_model=False),
            "cache-invalidation",
        )
        self.assertEqual(
            derive_tab_title("design-review", draft_path="/tmp/herdr-review-draft-1234.md",
                             branch="master", workdir=Path("/opt/my-service"), run_id="dr0001", multi_model=False),
            "my-service",
        )
        self.assertEqual(
            derive_tab_title("design-review", design_path="2026-12-15-semantic-tab-names-check-design.md",
                             workdir=Path("/opt/app"), run_id="dr0001", multi_model=False),
            "semantic-tab-names-check",
        )
        self.assertEqual(
            derive_tab_title("design-review", design_path="2026-12-15-semantic-tab-names-check-design.md",
                             workdir=Path("/opt/app"), run_id="dr0001", multi_model=True),
            "semantic-tab-names",
        )

        # review: branch -> file-backed plan stem (ignores free text) -> description -> workdir -> run_id
        plan_file = self.root / "2026-12-15-queue-titles-plan.md"
        plan_file.write_text("# Plan\n", encoding="utf-8")
        self.assertEqual(
            derive_tab_title("review", branch="feat/x", plan_path=plan_file,
                             description="Add queue titles", workdir=self.root, run_id="hr0001"),
            "x",
        )
        self.assertEqual(
            derive_tab_title("review", branch="master", plan_path=plan_file,
                             description="Add queue titles", workdir=self.root, run_id="hr0001"),
            "queue-titles",
        )
        # Free-text --plan is ignored, falling through to description.
        self.assertEqual(
            derive_tab_title("review", branch="master", plan_path="refactor auth and retry logic",
                             description="Fix OAuth token refresh on 401", workdir=self.root, run_id="hr0001"),
            "Fix OAuth token",
        )
        # "(not provided)" description is ignored, falling through to workdir name.
        app_dir = self.root / "herdr-review"
        app_dir.mkdir()
        self.assertEqual(
            derive_tab_title("review", branch="main", plan_path="not a file path",
                             description="(not provided)", workdir=app_dir, run_id="hr0001"),
            "herdr-review",
        )
        dashes_dir = self.root / "------"
        dashes_dir.mkdir()
        self.assertEqual(
            derive_tab_title("review", branch="HEAD", description="(not provided)", workdir=dashes_dir, run_id="hr0001"),
            "hr0001",
        )

    def test_format_tab_label_all_kinds_and_legacy(self):
        self.assertEqual(
            format_tab_label("delegate", "tab-names", run_id="dl0001", tab_prefix="dl", role="delegate",
                             profile="codex", multi_model=False),
            "dl: tab-names",
        )
        self.assertEqual(
            format_tab_label("design-review", "tab-names", run_id="dr0001", tab_prefix="dr", role="reviewer",
                             profile="codex", multi_model=False),
            "dr: tab-names",
        )
        self.assertEqual(
            format_tab_label("design-review", "tab-names", run_id="dr0001", tab_prefix="dr", role="reviewer",
                             profile="codex", multi_model=True),
            "dr tab-names: codex",
        )
        self.assertEqual(
            format_tab_label("review", "tab-names", run_id="hr0001", tab_prefix="rv", role="orchestrator"),
            "rv tab-names: orch",
        )
        self.assertEqual(
            format_tab_label("review", "tab-names", run_id="hr0001", tab_prefix="rv", role="reviewer", profile="codex"),
            "rv tab-names: codex",
        )
        self.assertEqual(
            format_tab_label("review", "tab-names", run_id="hr0001", tab_prefix="rv", role="fixer"),
            "rv tab-names: fixer",
        )
        # Legacy runs (tab_title=None)
        self.assertEqual(
            format_tab_label("delegate", None, run_id="dl0001", tab_prefix="dl", role="delegate",
                             profile="codex", multi_model=False),
            "dl-dl0001: codex",
        )
        self.assertEqual(
            format_tab_label("review", None, run_id="hr0001", tab_prefix="rv", role="orchestrator"),
            "rv-hr0001: orch",
        )
        self.assertEqual(
            format_tab_label("review", None, run_id="hr0001", tab_prefix="rv", role="fixer"),
            "rv-hr0001: fixer",
        )
        self.assertEqual(
            format_tab_label("design-review", None, run_id="dr0001", tab_prefix="dr", role="reviewer",
                             profile="codex", multi_model=False),
            "dr-dr0001: codex",
        )
        # Whitespace-only tab_title falls back to legacy format; surrounding spaces are stripped.
        self.assertEqual(
            format_tab_label("delegate", "   \t ", run_id="dl0001", tab_prefix="dl", role="delegate",
                             profile="codex", multi_model=False),
            "dl-dl0001: codex",
        )
        self.assertEqual(
            format_tab_label("delegate", "  tab-names  ", run_id="dl0001", tab_prefix="dl", role="delegate",
                             profile="codex", multi_model=False),
            "dl: tab-names",
        )

    def test_collision_disambiguation_with_suffixed_tabs_and_unclosed_runs(self):
        # strip_tab_suffix strips all known suffixes and preserves plain labels.
        for suffix in KNOWN_TAB_SUFFIXES:
            self.assertEqual(strip_tab_suffix(f"dl: msk1-backup{suffix}"), "dl: msk1-backup")

        # matches_herdr_session semantics.
        self.assertFalse(matches_herdr_session(None, {"HERDR_SESSION": "s1"}))
        self.assertFalse(matches_herdr_session({}, {"HERDR_SESSION": "s1"}))
        self.assertTrue(matches_herdr_session({"herdr_session": "s1"}, {"HERDR_SESSION": "s1"}))
        self.assertFalse(matches_herdr_session({"herdr_session": "s1"}, {"HERDR_SESSION": "s2"}))
        self.assertTrue(matches_herdr_session(
            {"herdr_socket_path": "/tmp/a.sock", "herdr_session": "s1"},
            {"HERDR_SOCKET_PATH": "/tmp/a.sock", "HERDR_SESSION": "s1"},
        ))
        self.assertFalse(matches_herdr_session(
            {"herdr_socket_path": "/tmp/a.sock", "herdr_session": "s1"},
            {"HERDR_SOCKET_PATH": "/tmp/a.sock", "HERDR_SESSION": "s2"},
        ))

        runs_dir = self.root / "runs"
        herdr = FakeHerdr()
        herdr.tab_labels["w1:t2"] = "dl: msk1-backup ❓"
        environ = {"HERDR_SESSION": "sess-1"}

        active = collect_active_tab_labels(herdr, runs_dir, environ)
        self.assertIn("dl: msk1-backup", active)

        # No collision -> unchanged.
        self.assertEqual(
            disambiguate_tab_title(
                "delegate", "other-task", active_labels=active, workdir=Path("/opt/repo-b"),
                run_id="dl0002", tab_prefix="dl", roles_profiles=[("delegate", "codex")], multi_model=False,
            ),
            "other-task",
        )

        # First collision in another repo -> "<title>/<repo>".
        first = disambiguate_tab_title(
            "delegate", "msk1-backup", active_labels=active, workdir=Path("/opt/repo-b"),
            run_id="dl0002", tab_prefix="dl", roles_profiles=[("delegate", "codex")], multi_model=False,
        )
        self.assertEqual(first, "msk1-backup/repo-b")
        self.assertLessEqual(len(first), SINGLE_TAB_TITLE_MAX)

        # When "<title>/<repo>" is also active (same repo second run) -> "#2", then "#3", each <= max_len.
        active.add("dl: msk1-backup/repo-b")
        second = disambiguate_tab_title(
            "delegate", "msk1-backup", active_labels=active, workdir=Path("/opt/repo-b"),
            run_id="dl0003", tab_prefix="dl", roles_profiles=[("delegate", "codex")], multi_model=False,
        )
        self.assertEqual(second, "msk1-backup #2")
        self.assertLessEqual(len(second), SINGLE_TAB_TITLE_MAX)

        active.add("dl: msk1-backup #2")
        third = disambiguate_tab_title(
            "delegate", "msk1-backup", active_labels=active, workdir=Path("/opt/repo-b"),
            run_id="dl0004", tab_prefix="dl", roles_profiles=[("delegate", "codex")], multi_model=False,
        )
        self.assertEqual(third, "msk1-backup #3")
        self.assertLessEqual(len(third), SINGLE_TAB_TITLE_MAX)

        # Long title + long repo stays strictly <= MULTI_TAB_TITLE_MAX (18) for both /<repo> and #N.
        long_active = {"rv very-long-title-18: codex"}
        long_repo_title = disambiguate_tab_title(
            "review", "very-long-title-18", active_labels=long_active,
            workdir=Path("/opt/extremely-long-repository-name"), run_id="hr0002", tab_prefix="rv",
            roles_profiles=[("orchestrator", None), ("reviewer", "codex"), ("fixer", None)], multi_model=True,
        )
        self.assertIn("/", long_repo_title)
        self.assertLessEqual(len(long_repo_title), MULTI_TAB_TITLE_MAX)

        long_active.add(f"rv {long_repo_title}: codex")
        long_num_title = disambiguate_tab_title(
            "review", "very-long-title-18", active_labels=long_active,
            workdir=Path("/opt/extremely-long-repository-name"), run_id="hr0003", tab_prefix="rv",
            roles_profiles=[("orchestrator", None), ("reviewer", "codex"), ("fixer", None)], multi_model=True,
        )
        self.assertTrue(long_num_title.endswith(" #2"), long_num_title)
        self.assertLessEqual(len(long_num_title), MULTI_TAB_TITLE_MAX)

        # Second colliding run whose tab_title fell back to a workdir name longer than max_len // 2
        # must skip "<repo-prefix>/<repo-prefix>" duplication and go straight to "#2".
        self.assertEqual(
            disambiguate_tab_title(
                "review", "herdr-review", active_labels={"rv herdr-review: orch"},
                workdir=Path("/opt/herdr-review"), run_id="hr0004", tab_prefix="rv",
                roles_profiles=[("orchestrator", None), ("reviewer", "codex"), ("fixer", None)], multi_model=True,
            ),
            "herdr-review #2",
        )
        self.assertEqual(
            disambiguate_tab_title(
                "delegate", "payment-service-api", active_labels={"dl: payment-service-api"},
                workdir=Path("/opt/payment-service-api"), run_id="dl0005", tab_prefix="dl",
                roles_profiles=[("delegate", "codex")], multi_model=False,
            ),
            "payment-service-api #2",
        )

        # Unclosed run on disk in same session contributes tab_label even when tab_list fails;
        # closed runs and different-session runs are ignored.
        def write_run(proj: str, name: str, run_json: dict, status_json: dict) -> None:
            d = runs_dir / proj / name
            d.mkdir(parents=True)
            (d / "run.json").write_text(json.dumps(run_json), encoding="utf-8")
            (d / "status.json").write_text(json.dumps(status_json), encoding="utf-8")

        write_run(
            "repo-a-111111", "20261216-000001-dl0001",
            {"run_kind": "delegate", "run_id": "dl0001", "herdr_session": "sess-1"},
            {"closed_at": None, "agents": {"dl0001-codex": {"tab_label": "dl: disk-open"}}},
        )
        write_run(
            "repo-a-111111", "20261216-000002-hr0001",
            {"run_kind": "review", "run_id": "hr0001", "herdr_session": "sess-1"},
            {"closed_at": None, "orchestrator": {"tab_label": "rv disk-rv: orch"}, "agents": {}},
        )
        write_run(
            "repo-a-111111", "20261216-000003-dr0001",
            {"run_kind": "design-review", "run_id": "dr0001", "tab_title": "prep-dr",
             "herdr_session": "sess-1", "reviewers": [{"profile": "codex"}]},
            {"closed_at": None, "agents": {}},
        )
        write_run(
            "repo-a-111111", "20261216-000004-dl0002",
            {"run_kind": "delegate", "run_id": "dl0002", "herdr_session": "sess-1"},
            {"closed_at": "2026-12-16T01:00:00+00:00", "agents": {"dl0002-codex": {"tab_label": "dl: already-closed"}}},
        )
        write_run(
            "repo-b-222222", "20261216-000005-dl0003",
            {"run_kind": "delegate", "run_id": "dl0003", "herdr_session": "other-session"},
            {"closed_at": None, "agents": {"dl0003-codex": {"tab_label": "dl: foreign-session"}}},
        )
        write_run(
            "repo-a-111111", "20261216-000006-dl0004",
            {"run_kind": "delegate", "run_id": "dl0004", "tab_title": "   ", "herdr_session": "sess-1"},
            {"closed_at": None, "agents": {}},
        )

        failing_herdr = FakeHerdr()
        failing_herdr.tab_list_error = ("herdr_failed", "connection refused")
        disk_labels = collect_active_tab_labels(failing_herdr, runs_dir, environ)
        self.assertIn("dl: disk-open", disk_labels)
        self.assertIn("rv disk-rv: orch", disk_labels)
        self.assertIn("dr: prep-dr", disk_labels)
        self.assertNotIn("dl: already-closed", disk_labels)
        self.assertNotIn("dl: foreign-session", disk_labels)
        self.assertFalse(any(lbl.startswith("dl:  ") or lbl == "dl: " for lbl in disk_labels), disk_labels)
        self.assertNotIn("dl-dl0004: delegate", disk_labels)
        self.assertFalse(any("dl0004" in lbl for lbl in disk_labels), disk_labels)

    def test_collect_active_tab_labels_avoids_phantom_collisions_when_tab_list_ok(self):
        runs_dir = self.root / "runs-phantom"
        environ = {"HERDR_SESSION": "sess-1"}

        def write_run(proj: str, name: str, run_json: dict, status_json: dict) -> None:
            d = runs_dir / proj / name
            d.mkdir(parents=True)
            (d / "run.json").write_text(json.dumps(run_json), encoding="utf-8")
            (d / "status.json").write_text(json.dumps(status_json), encoding="utf-8")

        # 1) Manually-closed runs across closable phases (finished/aborted/failed) and delegated
        #    have closed_at=None on disk, but are NOT in herdr.tab_list() -> NO phantom collisions.
        write_run(
            "repo-a-111111", "20261216-000001-dl0001",
            {"run_kind": "delegate", "run_id": "dl0001", "tab_title": "dl-fin", "herdr_session": "sess-1"},
            {"phase": "finished", "closed_at": None, "agents": {"dl0001-codex": {"tab_label": "dl: dl-fin"}}},
        )
        write_run(
            "repo-a-111111", "20261216-000002-dl0002",
            {"run_kind": "delegate", "run_id": "dl0002", "tab_title": "dl-fail", "herdr_session": "sess-1"},
            {"phase": "failed", "closed_at": None, "agents": {"dl0002-codex": {"tab_label": "dl: dl-fail"}}},
        )
        write_run(
            "repo-a-111111", "20261216-000003-dl0003",
            {"run_kind": "delegate", "run_id": "dl0003", "tab_title": "dl-abort", "herdr_session": "sess-1"},
            {"phase": "aborted", "closed_at": None, "agents": {"dl0003-codex": {"tab_label": "dl: dl-abort"}}},
        )
        write_run(
            "repo-a-111111", "20261216-000004-dl0004",
            {"run_kind": "delegate", "run_id": "dl0004", "tab_title": "dl-open", "herdr_session": "sess-1"},
            {"phase": "delegated", "closed_at": None, "agents": {"dl0004-codex": {"tab_label": "dl: dl-open"}}},
        )
        write_run(
            "repo-a-111111", "20261216-000005-hr0001",
            {"run_kind": "review", "run_id": "hr0001", "tab_title": "rv-fin", "herdr_session": "sess-1",
             "reviewers": [{"profile": "codex"}]},
            {"phase": "finished", "closed_at": None, "orchestrator": {"tab": "w1:t2", "tab_label": "rv rv-fin: orch"}, "agents": {}},
        )
        write_run(
            "repo-a-111111", "20261216-000006-hr0002",
            {"run_kind": "review", "run_id": "hr0002", "tab_title": "rv-abort", "herdr_session": "sess-1",
             "reviewers": [{"profile": "codex"}]},
            {"phase": "aborted", "closed_at": None, "orchestrator": {"tab": "w1:t3", "tab_label": "rv rv-abort: orch"}, "agents": {}},
        )
        # Non-starting design-review whose reviewer tab was manually closed (absent from tab_list)
        write_run(
            "repo-a-111111", "20261216-000007-dr0001",
            {"run_kind": "design-review", "run_id": "dr0001", "tab_title": "dr-rev", "herdr_session": "sess-1",
             "reviewers": [{"profile": "codex"}]},
            {"phase": "reviewing", "closed_at": None, "agents": {"dr0001-codex": {"tab": "w1:t4", "tab_label": "dr: dr-rev"}}},
        )
        # Active review whose orchestrator tab was manually closed (w1:t5 not in live_tab_ids)
        write_run(
            "repo-a-111111", "20261216-000008-hr0003",
            {"run_kind": "review", "run_id": "hr0003", "tab_title": "rv-dead-orch", "herdr_session": "sess-1",
             "reviewers": [{"profile": "codex"}]},
            {"phase": "reviewing", "closed_at": None, "orchestrator": {"tab": "w1:t5", "tab_label": "rv rv-dead-orch: orch"}, "agents": {}},
        )

        # 2) Runs that CAN still spawn future tabs MUST reserve planned labels even with working tab_list:
        #    - Prepared design-review (phase == "starting")
        write_run(
            "repo-a-111111", "20261216-000009-dr0002",
            {"run_kind": "design-review", "run_id": "dr0002", "tab_title": "dr-start", "herdr_session": "sess-1",
             "reviewers": [{"profile": "codex"}, {"profile": "opus"}]},
            {"phase": "starting", "closed_at": None, "agents": {}},
        )
        #    - Active review with live orchestrator tab in live_tab_ids (may still spawn reviewers/fixer)
        write_run(
            "repo-a-111111", "20261216-000010-hr0004",
            {"run_kind": "review", "run_id": "hr0004", "tab_title": "rv-live", "herdr_session": "sess-1",
             "reviewers": [{"profile": "codex"}]},
            {"phase": "reviewing", "closed_at": None, "orchestrator": {"tab": "w1:t10", "tab_label": "rv rv-live: orch"}, "agents": {}},
        )
        #    - Active review with orchestrator tab not yet recorded (still starting/launching)
        write_run(
            "repo-a-111111", "20261216-000011-hr0005",
            {"run_kind": "review", "run_id": "hr0005", "tab_title": "rv-notab", "herdr_session": "sess-1",
             "reviewers": [{"profile": "codex"}]},
            {"phase": "reviewing", "closed_at": None, "orchestrator": None, "agents": {}},
        )
        #    - Review in phase == "starting"
        write_run(
            "repo-a-111111", "20261216-000012-hr0006",
            {"run_kind": "review", "run_id": "hr0006", "tab_title": "rv-start", "herdr_session": "sess-1",
             "reviewers": [{"profile": "codex"}]},
            {"phase": "starting", "closed_at": None, "orchestrator": {"tab": "w1:t12"}, "agents": {}},
        )
        #    - Delegate in phase == "starting" (concurrent launch before tab creation completes)
        write_run(
            "repo-a-111111", "20261216-000013-dl0005",
            {"run_kind": "delegate", "run_id": "dl0005", "tab_title": "dl-start", "herdr_session": "sess-1"},
            {"phase": "starting", "closed_at": None, "agents": {}},
        )

        live_herdr = FakeHerdr()
        live_herdr.tab_labels["w1:t10"] = "rv rv-live: orch ❓"
        live_herdr.tab_labels["w1:t99"] = "dl: live-only ✓"

        labels = collect_active_tab_labels(live_herdr, runs_dir, environ)

        # Live tabs from tab_list()
        self.assertIn("rv rv-live: orch", labels)
        self.assertIn("dl: live-only", labels)

        # Planned labels reserved for runs that can still create future tabs
        self.assertIn("dr dr-start: codex", labels)
        self.assertIn("dr dr-start: opus", labels)
        self.assertIn("rv rv-live: codex", labels)
        self.assertIn("rv rv-live: fixer", labels)
        self.assertIn("rv rv-notab: orch", labels)
        self.assertIn("rv rv-notab: fixer", labels)
        self.assertIn("rv rv-start: orch", labels)
        self.assertIn("rv rv-start: fixer", labels)
        self.assertIn("dl: dl-start", labels)

        # Manually-closed runs produce ZERO phantom collisions
        for phantom in (
            "dl: dl-fin",
            "dl: dl-fail",
            "dl: dl-abort",
            "dl: dl-open",
            "rv rv-fin: orch",
            "rv rv-fin: codex",
            "rv rv-fin: fixer",
            "rv rv-abort: orch",
            "dr: dr-rev",
            "rv rv-dead-orch: orch",
            "rv rv-dead-orch: codex",
            "rv rv-dead-orch: fixer",
        ):
            self.assertNotIn(phantom, labels, f"phantom collision leaked: {phantom}")

        # 3) When tab_list() fails, full disk fallback still harvests unclosed same-session runs
        failing_herdr = FakeHerdr()
        failing_herdr.tab_list_error = ("herdr_failed", "socket error")
        fallback_labels = collect_active_tab_labels(failing_herdr, runs_dir, environ)
        for expected in (
            "dl: dl-fin",
            "dl: dl-fail",
            "dl: dl-abort",
            "dl: dl-open",
            "rv rv-fin: orch",
            "dr: dr-rev",
            "rv rv-dead-orch: orch",
            "dr dr-start: codex",
        ):
            self.assertIn(expected, fallback_labels)

    def test_non_utf8_corrupted_json_skipped_by_session_scanners(self):
        runs_dir = self.root / "runs-corrupt"
        proj_dir = runs_dir / "repo-a-111111"

        bad_status = proj_dir / "20261216-000001-dl0001"
        bad_status.mkdir(parents=True)
        (bad_status / "status.json").write_bytes(b"\xff\xfe")
        (bad_status / "run.json").write_text(
            json.dumps({"run_kind": "delegate", "run_id": "dl0001", "herdr_session": "sess-1"}),
            encoding="utf-8",
        )

        bad_run = proj_dir / "20261216-000002-hr0001"
        bad_run.mkdir(parents=True)
        (bad_run / "status.json").write_text(
            json.dumps({"phase": "reviewing", "closed_at": None, "agents": {}}),
            encoding="utf-8",
        )
        (bad_run / "run.json").write_bytes(b"\xff\xfe")

        valid_run = proj_dir / "20261216-000003-dr0001"
        valid_run.mkdir(parents=True)
        (valid_run / "run.json").write_text(
            json.dumps({
                "run_kind": "design-review",
                "run_id": "dr0001",
                "tab_title": "valid-dr",
                "herdr_session": "sess-1",
                "reviewers": [{"profile": "codex"}],
            }),
            encoding="utf-8",
        )
        (valid_run / "status.json").write_text(
            json.dumps({"phase": "starting", "closed_at": None, "agents": {}}),
            encoding="utf-8",
        )

        environ = {"HERDR_SESSION": "sess-1"}
        herdr_ok = FakeHerdr()
        self.assertEqual(collect_active_tab_labels(herdr_ok, runs_dir, environ), {"dr: valid-dr"})

        herdr_fail = FakeHerdr()
        herdr_fail.tab_list_error = ("herdr_failed", "down")
        self.assertEqual(collect_active_tab_labels(herdr_fail, runs_dir, environ), {"dr: valid-dr"})

        self.assertEqual(
            unfinished_run_entries(proj_dir),
            [
                ("review", "20261216-000002-hr0001", "reviewing"),
                ("design-review", "20261216-000003-dr0001", "starting"),
            ],
        )
        self.assertEqual(
            unfinished_runs(proj_dir),
            [
                "another code review is not finished: 20261216-000002-hr0001 (reviewing)",
                "another design-review is not finished: 20261216-000003-dr0001 [valid-dr] (starting)",
            ],
        )

    def test_unfinished_runs_includes_tab_title_when_present(self):
        project_dir = self.root / "runs" / "proj-titles"
        dl = project_dir / "20261216-000000-dl0001"
        dl.mkdir(parents=True)
        (dl / "run.json").write_text(json.dumps({"run_kind": "delegate", "tab_title": "auth-retry"}), encoding="utf-8")
        (dl / "status.json").write_text(json.dumps({"phase": "delegated", "agents": {}}), encoding="utf-8")

        legacy = project_dir / "20261216-000001-hr0001"
        legacy.mkdir(parents=True)
        (legacy / "run.json").write_text(json.dumps({"run_kind": "review"}), encoding="utf-8")
        (legacy / "status.json").write_text(json.dumps({"phase": "reviewing", "agents": {}}), encoding="utf-8")

        self.assertEqual(
            unfinished_run_entries(project_dir),
            [
                ("delegate", "20261216-000000-dl0001", "delegated"),
                ("review", "20261216-000001-hr0001", "reviewing"),
            ],
        )
        self.assertEqual(
            unfinished_runs(project_dir),
            [
                "a delegation is still running: 20261216-000000-dl0001 [auth-retry] (delegated)",
                "another code review is not finished: 20261216-000001-hr0001 (reviewing)",
            ],
        )

    def test_start_single_tab_agent_on_tab_created_receives_terminal_id(self):
        run_dir = self.root / "on-tab-created"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0099", repo=str(self.root))
        herdr = FakeHerdr()
        spec = {"name": "dl0099-codex", "profile": "codex", "kind": "codex", "args": [], "env_keys": []}
        created: list[tuple[str, str, str | None]] = []
        tab_id, pane_id = start_single_tab_agent(
            herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
            spec=spec, tab_label="dl: demo", env={}, prompt_text="Read handoff.md",
            role_label="delegate", log=lambda _: None,
            on_tab_created=lambda t, p, tid: created.append((t, p, tid)),
        )
        self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
        self.assertEqual(created, [("w1:t2", "w1:p2", "term_fake_2")])

    def test_collect_active_tab_labels_handles_permission_error_on_is_file(self):
        runs_dir = self.root / "runs-perm"
        valid_run = runs_dir / "repo-a-111111" / "20261216-000001-dr0001"
        valid_run.mkdir(parents=True)
        (valid_run / "run.json").write_text(
            json.dumps({
                "run_kind": "design-review",
                "run_id": "dr0001",
                "tab_title": "perm-dr",
                "herdr_session": "sess-1",
                "reviewers": [{"profile": "codex"}],
            }),
            encoding="utf-8",
        )
        (valid_run / "status.json").write_text(
            json.dumps({"phase": "starting", "closed_at": None, "agents": {}}),
            encoding="utf-8",
        )
        environ = {"HERDR_SESSION": "sess-1"}
        herdr_ok = FakeHerdr()
        herdr_ok.tab_labels["w1:t2"] = "dl: live-tab"
        with mock.patch.object(Path, "is_file", side_effect=PermissionError("permission denied")):
            labels = collect_active_tab_labels(herdr_ok, runs_dir, environ)
        self.assertEqual(labels, {"dl: live-tab", "dr: perm-dr"})

    def test_terminal_owner_finds_orchestrator_and_agent_and_skips_self_symlinks_and_broken(self):
        runs_dir = self.root / "runs-owners"
        proj_a = runs_dir / "repo-a-111111"
        proj_b = runs_dir / "repo-b-222222"

        self_run = proj_a / "20261216-000001-dl0001"
        self_run.mkdir(parents=True)
        (self_run / "status.json").write_text(
            json.dumps({"agents": {"dl0001-codex": {"terminal_id": "term_self"}}}),
            encoding="utf-8",
        )

        orch_run = proj_a / "20261216-000002-hr0001"
        orch_run.mkdir(parents=True)
        (orch_run / "status.json").write_text(
            json.dumps({
                "closed_at": "2026-12-16T01:00:00+00:00",
                "orchestrator": {"terminal_id": "term_orch"},
                "agents": {},
            }),
            encoding="utf-8",
        )

        agent_run = proj_b / "20261216-000003-dl0002"
        agent_run.mkdir(parents=True)
        (agent_run / "status.json").write_text(
            json.dumps({"agents": {"dl0002-codex": {"terminal_id": "term_agent"}}}),
            encoding="utf-8",
        )

        # Symlinked run dir pointing to a run outside runs_dir holding term_symlink (must be skipped)
        outside_run = self.root / "outside-run"
        outside_run.mkdir()
        (outside_run / "status.json").write_text(
            json.dumps({"agents": {"x": {"terminal_id": "term_symlink"}}}),
            encoding="utf-8",
        )
        (proj_a / "latest-delegate").symlink_to(outside_run)

        # Broken status.json (non-UTF-8 and non-object JSON) must be skipped
        broken_run = proj_a / "20261216-000004-hr0002"
        broken_run.mkdir(parents=True)
        (broken_run / "status.json").write_bytes(b"\xff\xfe")
        non_obj_run = proj_a / "20261216-000005-hr0003"
        non_obj_run.mkdir(parents=True)
        (non_obj_run / "status.json").write_text("[]", encoding="utf-8")

        # Finds orchestrator's terminal (including closed run) and agent's terminal
        self.assertEqual(terminal_owner(runs_dir, "term_orch", but=self_run), orch_run)
        self.assertEqual(terminal_owner(runs_dir, "term_agent", but=self_run), agent_run)
        # Skips <but> even via unnormalized path
        self.assertIsNone(terminal_owner(runs_dir, "term_self", but=self_run / ".." / self_run.name))
        # Skips symlinked run directory and returns None when nobody owns the terminal
        self.assertIsNone(terminal_owner(runs_dir, "term_symlink", but=self_run))
        self.assertIsNone(terminal_owner(runs_dir, "term_nobody", but=self_run))

    def test_start_single_tab_agent_waits_for_agy_sensor_before_mcp_check_and_prompt(self):
        run_dir = self.root / "agy-wait-login"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0101", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0101-agy"
        herdr.screens[name] = "user@host:~$ agy ...\n"
        spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}

        def on_sleep(t: float) -> None:
            if t == 2.0:
                write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 0, "seq": 1})
                herdr.screens[name] = AGY_LOGIN_METHOD

        clock = FakeClock(on_sleep=on_sleep)
        with self.assertRaises(SessionError) as ctx:
            start_single_tab_agent(
                herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                clock=clock, sleep=clock.sleep,
            )

        self.assertIn(AGY_LOGIN_REFUSAL, str(ctx.exception))
        self.assertEqual(clock.t, 12.0)
        self.assertEqual(len(herdr.calls_named("agent_read")), 1)
        self.assertEqual(herdr.calls_named("agent_prompt"), [])
        self.assertEqual(herdr.calls_named("tab_close"), [])
        disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(disk["phase"], "aborted")

    def test_start_single_tab_agent_aborts_early_with_masked_screen_when_agy_exits_during_wait(self):
        run_dir = self.root / "agy-exit-wait"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0102", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0102-agy"
        herdr.agent_status[name] = ["gone"]
        herdr.pane_screens["w1:p2"] = "fatal s3cret\n"
        herdr.mask_values = ["s3cret"]
        spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
        clock = FakeClock()

        with self.assertRaises(SessionError) as ctx:
            start_single_tab_agent(
                herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                clock=clock, sleep=clock.sleep,
            )

        msg = str(ctx.exception)
        self.assertIn("agent exited before its interface was ready", msg)
        self.assertIn("***", msg)
        self.assertNotIn("s3cret", msg)
        self.assertEqual(clock.t, 2.0)
        self.assertEqual(herdr.calls_named("agent_prompt"), [])
        self.assertEqual(herdr.calls_named("tab_close"), [])
        disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(disk["phase"], "aborted")
        self.assertIn("***", disk["abort_reason"])
        self.assertNotIn("s3cret", disk["abort_reason"])

    def test_start_single_tab_agent_masks_pane_read_on_agent_start_failure(self):
        run_dir = self.root / "start-fail-mask"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0103", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0103-codex"
        herdr.start_errors[name] = ("agent_start_failed", "boom")
        herdr.pane_screens["w1:p2"] = "TOKEN=s3cret\n"
        herdr.mask_values = ["s3cret"]
        spec = {"name": name, "profile": "codex", "kind": "codex", "args": [], "env_keys": []}

        with self.assertRaises(SessionError) as ctx:
            start_single_tab_agent(
                herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                spec=spec, tab_label="dl: codex", env={}, prompt_text="Read handoff.md",
                role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
            )

        msg = str(ctx.exception)
        self.assertIn("TOKEN=***", msg)
        self.assertNotIn("s3cret", msg)
        disk = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(disk["phase"], "aborted")
        self.assertIn("TOKEN=***", disk["abort_reason"])
        self.assertNotIn("s3cret", disk["abort_reason"])

    def test_start_single_tab_agent_soft_fallback_when_agy_sensor_never_appears(self):
        run_dir = self.root / "agy-soft-fallback"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0104", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0104-agy"
        herdr.screens[name] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
        clock = FakeClock()
        logs: list[str] = []

        tab_id, pane_id = start_single_tab_agent(
            herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
            spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
            role_label="delegate", log=logs.append, on_tab_created=lambda t, p, tid: None,
            clock=clock, sleep=clock.sleep,
        )

        self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
        self.assertEqual(clock.t, 30.0)
        self.assertEqual(len(herdr.calls_named("agent_read")), 1)
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)
        self.assertIn(f"{name}: no agy state file within 30s; going by herdr's status alone", logs)

    def test_start_single_tab_agent_catches_false_working_retries_once_and_succeeds(self):
        run_dir = self.root / "agy-false-working-retry"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0105", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0105-agy"
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        herdr.screens[name] = tui
        write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
        orig_prompt = herdr.agent_prompt
        attempts = {"n": 0}

        def prompt_hook(agent, text, until=None, timeout_ms=None):
            attempts["n"] += 1
            if attempts["n"] == 2:
                write_agy_state(run_dir, name, {"agent_state": "working", "context_window": 1000000, "seq": 2})
            return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

        herdr.agent_prompt = prompt_hook
        spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
        clock = FakeClock()
        logs: list[str] = []

        tab_id, pane_id = start_single_tab_agent(
            herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
            spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
            role_label="delegate", log=logs.append, on_tab_created=lambda t, p, tid: None,
            clock=clock, sleep=clock.sleep,
        )

        self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 2)
        self.assertEqual(clock.t, 15.0)
        self.assertTrue(any("herdr reported working, but agy sensor stayed idle" in line for line in logs), logs)
        self.assertIn("delegate prompt stalled, retrying once", logs)

    def test_start_single_tab_agent_aborts_when_retry_also_stays_idle_or_opens_confirm(self):
        # (a) Both attempts return r.ok=True while sensor stays idle -> agy-safe abort
        with self.subTest(case="retry_also_stays_idle"):
            run_dir = self.root / "agy-retry-idle"
            run_dir.mkdir(mode=0o700)
            status = RunStatus.create(run_dir, run_id="dl0106", repo=str(self.root))
            herdr = FakeHerdr()
            name = "dl0106-agy"
            herdr.screens[name] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
            write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
            spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
            clock = FakeClock()

            with self.assertRaises(SessionError) as ctx:
                start_single_tab_agent(
                    herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                    spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                    role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                    clock=clock, sleep=clock.sleep,
                )

            msg = str(ctx.exception)
            self.assertIn("herdr reported working, but agy sensor stayed idle", msg)
            self.assertNotIn("herdr agent prompt", msg)
            self.assertEqual(len(herdr.calls_named("agent_prompt")), 2)
            self.assertEqual(clock.t, 30.0)
            self.assertEqual(json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["phase"], "aborted")

        # (b) Retry opens confirm: True while stalling -> _refuse_into_dialog(..., after_retry=True)
        with self.subTest(case="retry_opens_confirm"):
            run_dir = self.root / "agy-retry-confirm"
            run_dir.mkdir(mode=0o700)
            status = RunStatus.create(run_dir, run_id="dl0107", repo=str(self.root))
            herdr = FakeHerdr()
            name = "dl0107-agy"
            herdr.screens[name] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
            write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
            orig_prompt = herdr.agent_prompt
            attempts = {"n": 0}

            def prompt_stalls_then_confirm(agent, text, until=None, timeout_ms=None):
                attempts["n"] += 1
                herdr.prompt_errors[agent] = ("agent_prompt_stalled", "no activity")
                if attempts["n"] == 2:
                    write_agy_state(
                        run_dir, name,
                        {"agent_state": "tool_use", "confirm": True, "context_window": 1000000, "seq": 2},
                    )
                return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

            herdr.agent_prompt = prompt_stalls_then_confirm
            spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
            clock = FakeClock()

            with self.assertRaises(SessionError) as ctx:
                start_single_tab_agent(
                    herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                    spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                    role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                    clock=clock, sleep=clock.sleep,
                )

            msg = str(ctx.exception)
            self.assertIn("the retry prompt stalled and agy now waits for a confirmation", msg)
            self.assertNotIn("no second prompt was sent", msg)
            self.assertNotIn("herdr agent prompt", msg)
            self.assertEqual(len(herdr.calls_named("agent_prompt")), 2)
            self.assertEqual(json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["phase"], "aborted")

    def test_start_single_tab_agent_post_retry_confirm_uses_observed_state_without_toctou(self):
        run_dir = self.root / "agy-post-retry-confirm-toctou"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0119", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0119-agy"
        herdr.screens[name] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
        orig_prompt = herdr.agent_prompt
        attempts = {"n": 0}

        def prompt_stalls_then_confirm(agent, text, until=None, timeout_ms=None):
            attempts["n"] += 1
            herdr.prompt_errors[agent] = ("agent_prompt_stalled", "no activity")
            if attempts["n"] == 2:
                write_agy_state(
                    run_dir, name,
                    {"agent_state": "tool_use", "confirm": True, "context_window": 1000000, "seq": 2},
                )
            return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

        herdr.agent_prompt = prompt_stalls_then_confirm
        real_read_state = agy.read_state
        post_confirm_reads = {"after_confirm": 0, "saw_confirm": False}

        def mutating_read_state(rdir, agent):
            st = real_read_state(rdir, agent)
            if post_confirm_reads["saw_confirm"]:
                post_confirm_reads["after_confirm"] += 1
            if isinstance(st, dict) and st.get("confirm") is True:
                post_confirm_reads["saw_confirm"] = True
                # Simulate confirm clearing on disk immediately after confirm_prompt reads it.
                write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 3})
            return st

        spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
        clock = FakeClock()

        with mock.patch("herdr_review.session.agy.read_state", side_effect=mutating_read_state):
            with self.assertRaises(SessionError) as ctx:
                start_single_tab_agent(
                    herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                    spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                    role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                    clock=clock, sleep=clock.sleep,
                )

        msg = str(ctx.exception)
        self.assertIn("the retry prompt stalled and agy now waits for a confirmation", msg)
        self.assertNotIn("no second prompt was sent", msg)
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 2)
        self.assertTrue(post_confirm_reads["saw_confirm"])
        self.assertEqual(post_confirm_reads["after_confirm"], 0)
        self.assertEqual(json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["phase"], "aborted")

    def test_start_single_tab_agent_suppresses_double_prompt_when_sensor_turns_working_after_stall(self):
        run_dir = self.root / "agy-dlw8h1"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0108", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0108-agy"
        herdr.screens[name] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        herdr.prompt_errors[name] = ("agent_prompt_stalled", "no activity")
        write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
        clock = FakeClock(
            on_sleep=lambda t: write_agy_state(
                run_dir, name, {"agent_state": "working", "context_window": 1000000, "seq": 2}
            ) if t == 6.0 else None
        )
        spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}

        tab_id, pane_id = start_single_tab_agent(
            herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
            spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
            role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
            clock=clock, sleep=clock.sleep,
        )

        self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)
        self.assertEqual(clock.t, 6.0)

    def test_start_single_tab_agent_rechecks_sensor_before_retry_after_mcp_check(self):
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"

        with self.subTest(case="turns_working_during_mcp_check"):
            run_dir = self.root / "agy-recheck-working"
            run_dir.mkdir(mode=0o700)
            status = RunStatus.create(run_dir, run_id="dl0109", repo=str(self.root))
            herdr = FakeHerdr()
            name = "dl0109-agy"
            streaming = (
                "Antigravity CLI 1.6.0\n"
                "• Reading handoff.md\n"
                "• Checking repository status\n"
                "• Inspecting test suite\n"
                "• Planning implementation steps\n"
                "• Running initial verification\n"
            )
            self.assertTrue(screen_changed_materially(tui, streaming))
            herdr.screens[name] = tui
            herdr.prompt_errors[name] = ("agent_prompt_stalled", "no activity")
            write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
            orig_read = herdr.agent_read
            reads = {"n": 0}

            def read_hook(agent, source="visible", lines=60):
                reads["n"] += 1
                if reads["n"] == 2:
                    write_agy_state(run_dir, name, {"agent_state": "working", "context_window": 1000000, "seq": 2})
                    herdr.screens[name] = streaming
                return orig_read(agent, source=source, lines=lines)

            herdr.agent_read = read_hook
            spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
            clock = FakeClock()

            tab_id, pane_id = start_single_tab_agent(
                herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                clock=clock, sleep=clock.sleep,
            )

            self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
            self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)
            self.assertEqual(reads["n"], 2)

        with self.subTest(case="turns_confirm_during_mcp_check"):
            run_dir = self.root / "agy-recheck-confirm"
            run_dir.mkdir(mode=0o700)
            status = RunStatus.create(run_dir, run_id="dl0110", repo=str(self.root))
            herdr = FakeHerdr()
            name = "dl0110-agy"
            herdr.screens[name] = tui
            herdr.prompt_errors[name] = ("agent_prompt_stalled", "no activity")
            write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
            orig_read = herdr.agent_read
            reads = {"n": 0}

            def read_confirm(agent, source="visible", lines=60):
                reads["n"] += 1
                if reads["n"] == 2:
                    write_agy_state(
                        run_dir, name,
                        {"agent_state": "tool_use", "confirm": True, "context_window": 1000000, "seq": 2},
                    )
                return orig_read(agent, source=source, lines=lines)

            herdr.agent_read = read_confirm
            spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
            clock = FakeClock()

            with self.assertRaises(SessionError) as ctx:
                start_single_tab_agent(
                    herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                    spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                    role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                    clock=clock, sleep=clock.sleep,
                )

            self.assertIn("waits for a confirmation", str(ctx.exception))
            self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)

        with self.subTest(case="turns_error_during_mcp_check"):
            run_dir = self.root / "agy-recheck-error"
            run_dir.mkdir(mode=0o700)
            status = RunStatus.create(run_dir, run_id="dl0111", repo=str(self.root))
            herdr = FakeHerdr()
            name = "dl0111-agy"
            herdr.screens[name] = tui
            herdr.prompt_errors[name] = ("agent_prompt_stalled", "no activity")
            write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
            orig_read = herdr.agent_read
            reads = {"n": 0}

            def read_error(agent, source="visible", lines=60):
                reads["n"] += 1
                if reads["n"] == 2:
                    write_agy_state(run_dir, name, {"agent_state": "error", "context_window": 1000000, "seq": 2})
                return orig_read(agent, source=source, lines=lines)

            herdr.agent_read = read_error
            spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
            clock = FakeClock()

            with self.assertRaises(SessionError) as ctx:
                start_single_tab_agent(
                    herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                    spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                    role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                    clock=clock, sleep=clock.sleep,
                )

            self.assertIn("agy entered error state after prompt", str(ctx.exception))
            self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)

    def test_start_single_tab_agent_aborts_without_retry_on_fresh_agy_error(self):
        for idx, (label, prompt_err) in enumerate((
            ("herdr_ok", None),
            ("agent_prompt_stalled", ("agent_prompt_stalled", "no activity")),
        )):
            with self.subTest(case=label):
                run_dir = self.root / f"agy-fresh-error-{idx}"
                run_dir.mkdir(mode=0o700)
                status = RunStatus.create(run_dir, run_id=f"dl012{idx}", repo=str(self.root))
                herdr = FakeHerdr()
                name = f"dl012{idx}-agy"
                herdr.screens[name] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
                write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
                if prompt_err is not None:
                    herdr.prompt_errors[name] = prompt_err
                orig_prompt = herdr.agent_prompt

                def prompt_writes_error(agent, text, until=None, timeout_ms=None):
                    write_agy_state(run_dir, name, {"agent_state": "error", "context_window": 1000000, "seq": 2})
                    return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

                herdr.agent_prompt = prompt_writes_error
                spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
                clock = FakeClock()

                with self.assertRaises(SessionError) as ctx:
                    start_single_tab_agent(
                        herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                        spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                        role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                        clock=clock, sleep=clock.sleep,
                    )

                msg = str(ctx.exception)
                self.assertIn("agy entered error state after prompt", msg)
                self.assertNotIn("herdr agent prompt", msg)
                self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)
                self.assertEqual(clock.t, 0.0)
                self.assertEqual(json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["phase"], "aborted")

    def test_start_single_tab_agent_accepts_confirm_after_ok_prompt_without_retry(self):
        run_dir = self.root / "agy-ok-confirm"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0113", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0113-agy"
        herdr.screens[name] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
        orig_prompt = herdr.agent_prompt

        def prompt_opens_confirm(agent, text, until=None, timeout_ms=None):
            write_agy_state(
                run_dir, name,
                {"agent_state": "tool_use", "confirm": True, "context_window": 1000000, "seq": 2},
            )
            return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

        herdr.agent_prompt = prompt_opens_confirm
        spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
        clock = FakeClock()
        logs: list[str] = []

        tab_id, pane_id = start_single_tab_agent(
            herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
            spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
            role_label="delegate", log=logs.append, on_tab_created=lambda t, p, tid: None,
            clock=clock, sleep=clock.sleep,
        )

        self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)
        self.assertEqual(clock.t, 0.0)
        self.assertTrue(any("confirmation" in line for line in logs), logs)

    def test_start_single_tab_agent_verifies_sensor_appearing_during_agent_prompt_after_fallback(self):
        run_dir = self.root / "agy-post-fallback-sensor"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0114", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0114-agy"
        herdr.screens[name] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        orig_prompt = herdr.agent_prompt
        attempts = {"n": 0}

        def prompt_creates_idle_then_working(agent, text, until=None, timeout_ms=None):
            attempts["n"] += 1
            if attempts["n"] == 1:
                write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
            else:
                write_agy_state(run_dir, name, {"agent_state": "working", "context_window": 1000000, "seq": 2})
            return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

        herdr.agent_prompt = prompt_creates_idle_then_working
        spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
        clock = FakeClock()
        logs: list[str] = []

        tab_id, pane_id = start_single_tab_agent(
            herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
            spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
            role_label="delegate", log=logs.append, on_tab_created=lambda t, p, tid: None,
            clock=clock, sleep=clock.sleep,
        )

        self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 2)
        self.assertEqual(clock.t, 45.0)
        self.assertIn(f"{name}: no agy state file within 30s; going by herdr's status alone", logs)
        self.assertTrue(any("herdr reported working, but agy sensor stayed idle" in line for line in logs), logs)

    def test_start_single_tab_agent_timeout_error_checks_sensor_with_zero_grace(self):
        run_dir = self.root / "agy-timeout-zero-grace"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0115", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0115-agy"
        herdr.screens[name] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        herdr.prompt_errors[name] = ("timeout", "herdr call timed out")
        write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
        orig_prompt = herdr.agent_prompt
        attempts = {"n": 0}

        def prompt_retry_works(agent, text, until=None, timeout_ms=None):
            attempts["n"] += 1
            if attempts["n"] == 2:
                write_agy_state(run_dir, name, {"agent_state": "working", "context_window": 1000000, "seq": 2})
            return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

        herdr.agent_prompt = prompt_retry_works
        spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
        clock = FakeClock()

        tab_id, pane_id = start_single_tab_agent(
            herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
            spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
            role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
            clock=clock, sleep=clock.sleep,
        )

        self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 2)
        self.assertEqual(clock.t, 0.0)
        self.assertEqual(clock.sleeps, [])

    def test_start_single_tab_agent_ignores_transient_agent_get_error_during_wait(self):
        run_dir = self.root / "agy-transient-alive"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0116", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0116-agy"
        herdr.screens[name] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        get_calls = {"n": 0}

        def transient_agent_get(agent):
            get_calls["n"] += 1
            herdr.calls.append(("agent_get", agent))
            return HerdrResult(False, 1, error_code="herdr_failed", message="ipc busy")

        herdr.agent_get = transient_agent_get
        orig_prompt = herdr.agent_prompt

        def prompt_working(agent, text, until=None, timeout_ms=None):
            write_agy_state(run_dir, name, {"agent_state": "working", "context_window": 1000000, "seq": 2})
            return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

        herdr.agent_prompt = prompt_working
        clock = FakeClock(
            on_sleep=lambda t: write_agy_state(
                run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1}
            ) if t == 3.0 else None
        )
        spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}

        tab_id, pane_id = start_single_tab_agent(
            herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
            spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
            role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
            clock=clock, sleep=clock.sleep,
        )

        self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
        self.assertEqual(get_calls["n"], 1)
        self.assertEqual(clock.t, 3.0)
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)

    def test_start_single_tab_agent_pre_retry_confirm_uses_already_read_state_without_toctou(self):
        run_dir = self.root / "agy-recheck-confirm-toctou"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0117", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0117-agy"
        herdr.screens[name] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        herdr.prompt_errors[name] = ("agent_prompt_stalled", "no activity")
        write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
        orig_read = herdr.agent_read
        reads = {"n": 0}

        def read_opens_confirm(agent, source="visible", lines=60):
            reads["n"] += 1
            if reads["n"] == 2:
                write_agy_state(
                    run_dir, name,
                    {"agent_state": "tool_use", "confirm": True, "context_window": 1000000, "seq": 2},
                )
            return orig_read(agent, source=source, lines=lines)

        herdr.agent_read = read_opens_confirm
        real_read_state = agy.read_state
        post_confirm_reads = {"after_confirm": 0, "saw_confirm": False}

        def mutating_read_state(rdir, agent):
            st = real_read_state(rdir, agent)
            if post_confirm_reads["saw_confirm"]:
                post_confirm_reads["after_confirm"] += 1
            if isinstance(st, dict) and st.get("confirm") is True:
                post_confirm_reads["saw_confirm"] = True
                # Simulate confirm clearing on disk immediately after the first read.
                write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 3})
            return st

        spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
        clock = FakeClock()

        with mock.patch("herdr_review.session.agy.read_state", side_effect=mutating_read_state):
            with self.assertRaises(SessionError) as ctx:
                start_single_tab_agent(
                    herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                    spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                    role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                    clock=clock, sleep=clock.sleep,
                )

        self.assertIn("waits for a confirmation", str(ctx.exception))
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)
        self.assertEqual(post_confirm_reads["after_confirm"], 0)

    def test_start_single_tab_agent_forwards_agy_poll_sec_to_confirm_prompt(self):
        run_dir = self.root / "agy-confirm-poll-sec"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0118", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0118-agy"
        herdr.screens[name] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
        clock = FakeClock(
            on_sleep=lambda t: write_agy_state(
                run_dir, name, {"agent_state": "working", "context_window": 1000000, "seq": 2}
            ) if t == 0.05 else None
        )
        spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}

        tab_id, pane_id = start_single_tab_agent(
            herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
            spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
            role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
            clock=clock, sleep=clock.sleep, agy_poll_sec=0.05,
        )

        self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
        self.assertEqual(clock.sleeps, [0.05])
        self.assertEqual(clock.t, 0.05)
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)

    def test_start_single_tab_agent_refuses_when_confirm_appears_before_prompt_once_reads_state(self):
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"

        with self.subTest(case="initial_prompt"):
            run_dir = self.root / "agy-prompt-once-confirm-init"
            run_dir.mkdir(mode=0o700)
            status = RunStatus.create(run_dir, run_id="dl0120", repo=str(self.root))
            herdr = FakeHerdr()
            name = "dl0120-agy"
            herdr.screens[name] = tui
            write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
            real_read_state = agy.read_state
            reads = {"n": 0}

            def read_opens_confirm_on_prompt_once(rdir, agent):
                reads["n"] += 1
                # 1st: wait_for_state, 2nd: start_single_tab_agent _refuse_into_dialog, 3rd: _prompt_once_single_tab before_state
                if reads["n"] == 3:
                    write_agy_state(
                        run_dir, name,
                        {"agent_state": "tool_use", "confirm": True, "context_window": 1000000, "seq": 2},
                    )
                return real_read_state(rdir, agent)

            spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
            clock = FakeClock()
            with mock.patch("herdr_review.session.agy.read_state", side_effect=read_opens_confirm_on_prompt_once):
                with self.assertRaises(SessionError) as ctx:
                    start_single_tab_agent(
                        herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                        spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                        role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                        clock=clock, sleep=clock.sleep,
                    )

            self.assertIn("no prompt was sent", str(ctx.exception))
            self.assertEqual(herdr.calls_named("agent_prompt"), [])

        with self.subTest(case="retry_prompt"):
            run_dir = self.root / "agy-prompt-once-confirm-retry"
            run_dir.mkdir(mode=0o700)
            status = RunStatus.create(run_dir, run_id="dl0121", repo=str(self.root))
            herdr = FakeHerdr()
            name = "dl0121-agy"
            herdr.screens[name] = tui
            herdr.prompt_errors[name] = ("agent_prompt_stalled", "no activity")
            write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
            real_read_state = agy.read_state
            after_mcp = {"reads": 0}
            orig_read = herdr.agent_read
            agent_reads = {"n": 0}

            def track_agent_read(agent, source="visible", lines=60):
                agent_reads["n"] += 1
                return orig_read(agent, source=source, lines=lines)

            def read_opens_confirm_on_retry_send(rdir, agent):
                # After the 2nd agent_read (pre-retry mcp_check), 1st read_state is post-mcp recheck, 2nd is retry _prompt_once
                if agent_reads["n"] >= 2:
                    after_mcp["reads"] += 1
                    if after_mcp["reads"] == 2:
                        write_agy_state(
                            run_dir, name,
                            {"agent_state": "tool_use", "confirm": True, "context_window": 1000000, "seq": 2},
                        )
                return real_read_state(rdir, agent)

            herdr.agent_read = track_agent_read
            spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
            clock = FakeClock()
            with mock.patch("herdr_review.session.agy.read_state", side_effect=read_opens_confirm_on_retry_send):
                with self.assertRaises(SessionError) as ctx:
                    start_single_tab_agent(
                        herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                        spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                        role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                        clock=clock, sleep=clock.sleep,
                    )

            self.assertIn("no second prompt was sent", str(ctx.exception))
            self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)

    def test_start_single_tab_agent_pre_retry_working_beats_refusal_and_unreadable_screen_and_skips_mcp(self):
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"

        with self.subTest(case="working_with_refusal_text_on_screen"):
            run_dir = self.root / "agy-working-beats-refusal"
            run_dir.mkdir(mode=0o700)
            status = RunStatus.create(run_dir, run_id="dl0122", repo=str(self.root))
            herdr = FakeHerdr()
            name = "dl0122-agy"
            herdr.screens[name] = tui
            herdr.prompt_errors[name] = ("agent_prompt_stalled", "no activity")
            write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
            orig_read = herdr.agent_read
            reads = {"n": 0}

            def read_quotes_refusal_while_working(agent, source="visible", lines=60):
                reads["n"] += 1
                if reads["n"] == 2:
                    write_agy_state(run_dir, name, {"agent_state": "working", "context_window": 1000000, "seq": 2})
                    herdr.screens[name] = AGY_LOGIN_OAUTH
                return orig_read(agent, source=source, lines=lines)

            herdr.agent_read = read_quotes_refusal_while_working
            spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
            clock = FakeClock()
            tab_id, pane_id = start_single_tab_agent(
                herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                clock=clock, sleep=clock.sleep,
            )
            self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
            self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)

        with self.subTest(case="working_with_unreadable_screen"):
            run_dir = self.root / "agy-working-beats-unreadable"
            run_dir.mkdir(mode=0o700)
            status = RunStatus.create(run_dir, run_id="dl0123", repo=str(self.root))
            herdr = FakeHerdr()
            name = "dl0123-agy"
            herdr.reads[name] = [tui, None, None]
            herdr.prompt_errors[name] = ("agent_prompt_stalled", "no activity")
            write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
            orig_read = herdr.agent_read
            reads = {"n": 0}

            def read_fails_while_working(agent, source="visible", lines=60):
                reads["n"] += 1
                if reads["n"] == 2:
                    write_agy_state(run_dir, name, {"agent_state": "working", "context_window": 1000000, "seq": 2})
                return orig_read(agent, source=source, lines=lines)

            herdr.agent_read = read_fails_while_working
            spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
            clock = FakeClock()
            tab_id, pane_id = start_single_tab_agent(
                herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                clock=clock, sleep=clock.sleep,
            )
            self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
            self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)

        with self.subTest(case="working_before_mcp_check_skips_mcp_check"):
            run_dir = self.root / "agy-working-skips-mcp"
            run_dir.mkdir(mode=0o700)
            status = RunStatus.create(run_dir, run_id="dl0124", repo=str(self.root))
            herdr = FakeHerdr()
            name = "dl0124-agy"
            herdr.screens[name] = tui
            herdr.prompt_errors[name] = ("agent_prompt_stalled", "no activity")
            write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
            real_confirm = agy.confirm_prompt

            def confirm_then_working(*args, **kwargs):
                res = real_confirm(*args, **kwargs)
                write_agy_state(run_dir, name, {"agent_state": "working", "context_window": 1000000, "seq": 2})
                return res

            spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
            clock = FakeClock()
            with mock.patch("herdr_review.session.agy.confirm_prompt", side_effect=confirm_then_working):
                tab_id, pane_id = start_single_tab_agent(
                    herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                    spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                    role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                    clock=clock, sleep=clock.sleep,
                )
            self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
            self.assertEqual(len(herdr.calls_named("agent_read")), 1)
            self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)

    def test_start_single_tab_agent_retry_checks_fresh_sensor_against_original_before_state(self):
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        cases = (
            ("working", {"agent_state": "idle", "seq": 1}, {"agent_state": "working", "seq": 2}, None),
            ("tasks_increased", {"agent_state": "idle", "tasks": 1, "seq": 1}, {"agent_state": "idle", "tasks": 2, "seq": 2}, None),
            ("error", {"agent_state": "idle", "seq": 1}, {"agent_state": "error", "seq": 2}, "agy entered error state after prompt"),
        )
        for idx, (label, before_st, retry_st, expected_err) in enumerate(cases):
            with self.subTest(case=label):
                run_dir = self.root / f"agy-retry-race-{label}"
                run_dir.mkdir(mode=0o700)
                status = RunStatus.create(run_dir, run_id=f"dl013{idx}", repo=str(self.root))
                herdr = FakeHerdr()
                name = f"dl013{idx}-agy"
                herdr.screens[name] = tui
                herdr.prompt_errors[name] = ("agent_prompt_stalled", "no activity")
                write_agy_state(run_dir, name, {"context_window": 1000000, **before_st})
                orig_read = herdr.agent_read
                agent_reads = {"n": 0}
                after_mcp = {"reads": 0}
                real_read_state = agy.read_state

                def track_agent_read(agent, source="visible", lines=60):
                    agent_reads["n"] += 1
                    return orig_read(agent, source=source, lines=lines)

                def late_transition_read_state(rdir, agent):
                    if agent_reads["n"] >= 2:
                        after_mcp["reads"] += 1
                        if after_mcp["reads"] == 2:
                            write_agy_state(run_dir, name, {"context_window": 1000000, **retry_st})
                    return real_read_state(rdir, agent)

                herdr.agent_read = track_agent_read
                spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
                clock = FakeClock()
                with mock.patch("herdr_review.session.agy.read_state", side_effect=late_transition_read_state):
                    if expected_err is None:
                        tab_id, pane_id = start_single_tab_agent(
                            herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                            spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                            role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                            clock=clock, sleep=clock.sleep,
                        )
                        self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
                    else:
                        with self.assertRaises(SessionError) as ctx:
                            start_single_tab_agent(
                                herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                                spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                                role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                                clock=clock, sleep=clock.sleep,
                            )
                        self.assertIn(expected_err, str(ctx.exception))
                self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)

    def test_start_single_tab_agent_skips_retry_when_sensor_file_disappears_but_keeps_soft_fallback(self):
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"

        with self.subTest(case="readable_sensor_disappears_before_retry"):
            run_dir = self.root / "agy-disappear-before-retry"
            run_dir.mkdir(mode=0o700)
            status = RunStatus.create(run_dir, run_id="dl0140", repo=str(self.root))
            herdr = FakeHerdr()
            name = "dl0140-agy"
            herdr.screens[name] = tui
            herdr.prompt_errors[name] = ("agent_prompt_stalled", "no activity")
            write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
            orig_read = herdr.agent_read
            reads = {"n": 0}

            def read_unlinks_state(agent, source="visible", lines=60):
                reads["n"] += 1
                if reads["n"] == 2:
                    agy.state_path(run_dir, name).unlink(missing_ok=True)
                return orig_read(agent, source=source, lines=lines)

            herdr.agent_read = read_unlinks_state
            spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
            clock = FakeClock()
            logs: list[str] = []
            with self.assertRaises(SessionError) as ctx:
                start_single_tab_agent(
                    herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                    spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                    role_label="delegate", log=logs.append, on_tab_created=lambda t, p, tid: None,
                    clock=clock, sleep=clock.sleep,
                )
            self.assertIn("agent_prompt_stalled", str(ctx.exception))
            self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)
            self.assertTrue(any("agy state file disappeared before retry" in line for line in logs), logs)

        with self.subTest(case="soft_fallback_without_initial_sensor_still_retries"):
            run_dir = self.root / "agy-soft-fallback-retry"
            run_dir.mkdir(mode=0o700)
            status = RunStatus.create(run_dir, run_id="dl0141", repo=str(self.root))
            herdr = FakeHerdr()
            name = "dl0141-agy"
            herdr.screens[name] = tui
            orig_prompt = herdr.agent_prompt
            attempts = {"n": 0}

            def prompt_stalls_then_ok(agent, text, until=None, timeout_ms=None):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    herdr.prompt_errors[agent] = ("agent_prompt_stalled", "no activity")
                else:
                    herdr.prompt_errors.pop(agent, None)
                return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

            herdr.agent_prompt = prompt_stalls_then_ok
            spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
            clock = FakeClock()
            tab_id, pane_id = start_single_tab_agent(
                herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                clock=clock, sleep=clock.sleep,
            )
            self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
            self.assertEqual(len(herdr.calls_named("agent_prompt")), 2)

    def test_start_single_tab_agent_logs_unsettled_state_after_settle_cap(self):
        run_dir = self.root / "agy-unsettled-cap-log"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0142", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0142-agy"
        herdr.screens[name] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        write_agy_state(run_dir, name, {"agent_state": "authenticating", "context_window": 0, "seq": 1})
        orig_prompt = herdr.agent_prompt

        def prompt_working(agent, text, until=None, timeout_ms=None):
            write_agy_state(run_dir, name, {"agent_state": "working", "context_window": 1000000, "seq": 2})
            return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

        herdr.agent_prompt = prompt_working
        spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
        clock = FakeClock()
        logs: list[str] = []

        tab_id, pane_id = start_single_tab_agent(
            herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
            spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
            role_label="delegate", log=logs.append, on_tab_created=lambda t, p, tid: None,
            clock=clock, sleep=clock.sleep,
        )
        self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
        self.assertEqual(clock.t, 10.0)
        self.assertIn(
            f"{name}: agy state did not settle within 10s (agent_state='authenticating', context_window=0); proceeding",
            logs,
        )

    def test_start_single_tab_agent_post_retry_refuse_into_dialog_does_not_mislabel_error_or_blocked(self):
        tui = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        for idx, (case, second_err, write_error_state, expected_code) in enumerate((
            ("agy_error", None, True, "agy_error"),
            ("agent_blocked", ("agent_blocked", "blocked by dialog"), False, "agent_blocked"),
        )):
            with self.subTest(case=case):
                run_dir = self.root / f"agy-post-retry-{case}"
                run_dir.mkdir(mode=0o700)
                status = RunStatus.create(run_dir, run_id=f"dl015{idx}", repo=str(self.root))
                herdr = FakeHerdr()
                name = f"dl015{idx}-agy"
                herdr.screens[name] = tui
                write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
                orig_prompt = herdr.agent_prompt
                attempts = {"n": 0}

                def prompt_hook(agent, text, until=None, timeout_ms=None):
                    attempts["n"] += 1
                    if attempts["n"] == 1:
                        herdr.prompt_errors[agent] = ("agent_prompt_stalled", "no activity")
                    else:
                        if second_err is not None:
                            herdr.prompt_errors[agent] = second_err
                            # Even if confirm appears on disk alongside agent_blocked, it must not be mislabeled as retry stall.
                            write_agy_state(
                                run_dir, name,
                                {"agent_state": "tool_use", "confirm": True, "context_window": 1000000, "seq": 2},
                            )
                        else:
                            herdr.prompt_errors.pop(agent, None)
                            if write_error_state:
                                write_agy_state(run_dir, name, {"agent_state": "error", "context_window": 1000000, "seq": 2})
                    return orig_prompt(agent, text, until=until, timeout_ms=timeout_ms)

                herdr.agent_prompt = prompt_hook
                real_confirm = agy.confirm_prompt

                def confirm_then_confirm_disk(*args, **kwargs):
                    res = real_confirm(*args, **kwargs)
                    if res.outcome == "error":
                        # Write confirm: True after agy_error so an unguarded _refuse_into_dialog would have mislabeled it.
                        write_agy_state(
                            run_dir, name,
                            {"agent_state": "tool_use", "confirm": True, "context_window": 1000000, "seq": 3},
                        )
                    return res

                spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
                clock = FakeClock()
                with mock.patch("herdr_review.session.agy.confirm_prompt", side_effect=confirm_then_confirm_disk):
                    with self.assertRaises(SessionError) as ctx:
                        start_single_tab_agent(
                            herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                            spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                            role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
                            clock=clock, sleep=clock.sleep,
                        )
                msg = str(ctx.exception)
                self.assertIn(expected_code, msg)
                self.assertNotIn("the retry prompt stalled and agy now waits for a confirmation", msg)
                self.assertEqual(len(herdr.calls_named("agent_prompt")), 2)

    def test_start_single_tab_agent_fallback_when_sensor_disappears_during_confirm_prompt(self):
        run_dir = self.root / "agy-session-confirm-fallback"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0160", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0160-agy"
        herdr.screens[name] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        write_agy_state(run_dir, name, {"agent_state": "idle", "context_window": 1000000, "seq": 1})
        clock = FakeClock(
            on_sleep=lambda t: agy.state_path(run_dir, name).unlink(missing_ok=True) if t == 1.0 else None
        )
        spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
        logs: list[str] = []

        tab_id, pane_id = start_single_tab_agent(
            herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
            spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
            role_label="delegate", log=logs.append, on_tab_created=lambda t, p, tid: None,
            clock=clock, sleep=clock.sleep,
        )
        self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)
        self.assertIn(
            f"{name}: agy state file disappeared during prompt confirmation; going by herdr's status alone",
            logs,
        )

    def test_start_single_tab_agent_active_before_state_with_seq_tick_stays_stalled_without_retry(self):
        run_dir = self.root / "agy-session-active-seq-tick"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0161", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0161-agy"
        herdr.screens[name] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        herdr.prompt_errors[name] = ("agent_prompt_stalled", "no activity")
        write_agy_state(
            run_dir, name,
            {"agent_state": "working", "context_window": 1000000, "seq": 4, "pending_input": 0},
        )
        clock = FakeClock(
            on_sleep=lambda t: write_agy_state(
                run_dir, name,
                {"agent_state": "working", "context_window": 1000000, "seq": 5, "pending_input": 0},
            ) if t == 0.5 else None
        )
        spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
        logs: list[str] = []

        with self.assertRaises(SessionError) as ctx:
            start_single_tab_agent(
                herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
                spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
                role_label="delegate", log=logs.append, on_tab_created=lambda t, p, tid: None,
                clock=clock, sleep=clock.sleep,
            )
        self.assertIn("agent_prompt_stalled", str(ctx.exception))
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)
        self.assertIn(f"{name}: agy sensor was already active before stalled prompt; not retrying", logs)

    def test_start_single_tab_agent_accepts_fast_turn_that_returned_to_idle_before_confirm(self):
        from herdr_review import sensor

        run_dir = self.root / "agy-session-fast-turn"
        run_dir.mkdir(mode=0o700)
        status = RunStatus.create(run_dir, run_id="dl0162", repo=str(self.root))
        herdr = FakeHerdr()
        name = "dl0162-agy"
        herdr.screens[name] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        state_file = agy.state_path(run_dir, name)
        idle_doc = {"agent_state": "idle", "confirm": False, "tasks": 0, "pending_input": 0,
                    "subagents": 0, "context_window": 1000000}
        sensor.write_state(state_file, idle_doc, seq=10)

        orig_prompt = herdr.agent_prompt

        def fast_turn_prompt(agent_name, text, **kw):
            sensor.write_state(state_file, {**idle_doc, "agent_state": "thinking"}, seq=11)
            sensor.write_state(state_file, idle_doc, seq=12)
            herdr.screens[name] = (
                "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n"
                "Completed quick turn.\nDone.\nMore output.\n>\n"
            )
            return orig_prompt(agent_name, text, **kw)

        herdr.agent_prompt = fast_turn_prompt
        spec = {"name": name, "profile": "agy", "kind": "agy", "args": [], "env_keys": []}
        clock = FakeClock()

        tab_id, pane_id = start_single_tab_agent(
            herdr=herdr, status=status, run_dir=run_dir, workspace_id="w1", workdir=self.root,
            spec=spec, tab_label="dl: agy", env={}, prompt_text="Read handoff.md",
            role_label="delegate", log=lambda _: None, on_tab_created=lambda t, p, tid: None,
            clock=clock, sleep=clock.sleep,
        )
        self.assertEqual((tab_id, pane_id), ("w1:t2", "w1:p2"))
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)
        self.assertEqual(clock.t, 0.0)


if __name__ == "__main__":
    unittest.main()
