import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from herdr_review import agy, exclusive
from herdr_review.cli import build_parser, cmd_delegate
from herdr_review.config import LAUNCH_ENV_PREFIX, launch_environ, load_config, parse_config
from herdr_review.delegate import (
    SKILL_FOR_MODE,
    DelegateError,
    DelegateOptions,
    DelegateWorkflow,
    launch_delegate,
)
from herdr_review.herdr import HerdrResult
from herdr_review.kinds import OPENCODE_CONFIG_NAME, opencode_config
from herdr_review.pool import RunnerError
from herdr_review.session import project_slug
from herdr_review.status import RunStatus
from tests.unit.fakeherdr import FakeHerdr
from tests.unit.test_agy import FakeClock

RAW = {
    "profiles": {
        "claude-opus": {
            "kind": "claude",
            "args": ["--model", "opus", "--add-dir", "{RUNS_PLACEHOLDER}"],
            "env": {"ANTHROPIC_AUTH_TOKEN": "s3cret-token-value", "CUSTOM_FLAG": "yes"},
        },
        "codex": {"kind": "codex", "args": ["-m", "gpt-5.5"]},
        "agy-dl": {"kind": "agy", "args": ["--mode", "auto"]},
        "mimo": {"kind": "opencode", "args": [], "env": {"OPENCODE_CONFIG_CONTENT": '{"model": "m"}'}},
        "ghost": {"kind": "nosuchbinary"},
    },
    "presets": {
        "default": {"reviewers": ["claude-opus", "codex"], "orchestrator": "claude-opus", "fixer": "codex"},
    },
    "settings": {"checkin_sec": 7},
}
ENV = {
    "HERDR_ENV": "1",
    "HERDR_WORKSPACE_ID": "w1",
    "HERDR_SESSION": "sess-1",
    "HERDR_SOCKET_PATH": "/tmp/herdr-test.sock",
}


def git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    return p.stdout.strip()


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


class DelegateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = make_repo(self.root)
        self.runs_dir = self.root / "runs"
        raw = json.loads(json.dumps(RAW))
        raw["profiles"]["claude-opus"]["args"] = ["--model", "opus", "--add-dir", str(self.runs_dir)]
        self.cfg = parse_config(raw, {})
        self.cfg.settings.runs_dir = self.runs_dir
        self.herdr = FakeHerdr()
        self.runner = self.root / "bin" / "herdr-review"
        self.runner.parent.mkdir()
        self.runner.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = {**ENV, "HOME": str(self.home)}
        self.plan = self.repo / "docs" / "superpowers" / "plans" / "2026-12-03-demo.md"
        self.plan.parent.mkdir(parents=True)
        self.plan.write_text("# Implementation Plan\n\n## Task 1\n", encoding="utf-8")
        patcher = mock.patch("herdr_review.pool.load_config", return_value=self.cfg)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def make_workflow(self, run_dir: Path, herdr: FakeHerdr | None = None) -> DelegateWorkflow:
        return DelegateWorkflow(run_dir, herdr=herdr or self.herdr, poll_sec=0, sleep=lambda s: None)

    def test_validation_checks_profile_mode_plan_and_unsafe_non_git_root(self):
        instr_file = self.root / "extra-instr.md"
        instr_file.write_text("Follow strict TDD.\n", encoding="utf-8")
        as_dir = self.root / "some-dir"
        as_dir.mkdir()
        missing = str(self.root / "does-not-exist.md")

        bad_cases = [
            ("unknown profile", DelegateOptions(profile="no-such", mode="subagent", plan=str(self.plan))),
            ("empty profile", DelegateOptions(profile="  ", mode="subagent", plan=str(self.plan))),
            ("missing executable", DelegateOptions(profile="ghost", mode="subagent", plan=str(self.plan))),
            ("invalid mode", DelegateOptions(profile="codex", mode="yolo", plan=str(self.plan))),
            ("empty plan", DelegateOptions(profile="codex", mode="subagent", plan="  ")),
            ("missing plan", DelegateOptions(profile="codex", mode="subagent", plan=missing)),
            ("plan is directory", DelegateOptions(profile="codex", mode="subagent", plan=str(as_dir))),
            ("unknown tilde user plan", DelegateOptions(profile="codex", mode="subagent", plan="~nosuchuser_herdr_review/plan.md")),
            ("missing design", DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan), design=missing)),
            ("design is directory", DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan), design=str(as_dir))),
            ("missing context_file", DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan), context_file=missing)),
            ("missing instructions_file", DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan), instructions_file=missing)),
            (
                "mutually exclusive instructions",
                DelegateOptions(
                    profile="codex",
                    mode="subagent",
                    plan=str(self.plan),
                    instructions="inline",
                    instructions_file=str(instr_file),
                ),
            ),
        ]
        for label, opts in bad_cases:
            with self.subTest(case=label), self.assertRaises(DelegateError):
                launch_delegate(opts, self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok)

        # Non-git $HOME is refused
        home_plan = self.home / "plan.md"
        home_plan.write_text("# Home Plan\n", encoding="utf-8")
        with self.assertRaises(DelegateError) as ctx:
            launch_delegate(
                DelegateOptions(profile="codex", mode="native", plan=str(home_plan)),
                self.cfg, self.herdr, self.env, self.home, self.runner, which=which_ok,
            )
        self.assertIn("outside git", str(ctx.exception).lower())

        # Invalid agy --settings fails preflight before creating run directory
        bad_agy_cfg = parse_config(
            {
                "profiles": {"agy-bad": {"kind": "agy", "args": ["--settings", "{not-json"]}},
                "presets": {},
            },
            {},
        )
        bad_agy_cfg.settings.runs_dir = self.runs_dir
        with self.assertRaises(DelegateError):
            launch_delegate(
                DelegateOptions(profile="agy-bad", mode="subagent", plan=str(self.plan)),
                bad_agy_cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok,
            )

        # No run directory or herdr tabs should have been created by any failed preflight
        self.assertFalse(self.runs_dir.exists())
        self.assertEqual(self.herdr.calls_named("tab_create"), [])

    def test_launch_delegate_creates_clean_env_interactive_opencode_and_agy_allow_rules(self):
        # Seed an existing code-review `latest` symlink to ensure delegate never touches it.
        project_dir = self.runs_dir / project_slug(self.repo)
        project_dir.mkdir(parents=True)
        existing_review_target = "20261203-090000-hr0001"
        (project_dir / "latest").symlink_to(existing_review_target)

        # Seed user agy settings to verify permission merge keeps user rules + adds delegate_rules.
        user_agy = self.home / agy.USER_SETTINGS
        user_agy.parent.mkdir(parents=True)
        user_agy.write_text(
            json.dumps({"permissions": {"allow": ["command(git status)"], "deny": ["command(rm -rf /)"]}}),
            encoding="utf-8",
        )

        # 1) Claude profile: default --no-focus, clean env, unified session --settings, inline instructions staged
        launch_env = {
            **self.env,
            "HERDR_REVIEW_CONFIG": "/etc/custom-herdr.yaml",
            "XDG_CONFIG_HOME": "/tmp/xdg-custom",
            "HERDR_REVIEW_RUN": "/old/review/run",
            "HERDR_REVIEW_AGENT": "hr0001-orch",
            "GIT_OPTIONAL_LOCKS": "0",
        }
        res_claude = launch_delegate(
            DelegateOptions(
                profile="claude-opus",
                mode="subagent",
                plan=str(self.plan),
                instructions="Keep commit history clean.",
                focus=False,
            ),
            self.cfg, self.herdr, launch_env, self.repo, self.runner, which=which_ok, run_id="dl0001",
        )
        run_dir = Path(res_claude["run_dir"])
        self.assertEqual(res_claude["run_id"], "dl0001")
        self.assertEqual(res_claude["mode"], "subagent")
        self.assertEqual(res_claude["skill"], SKILL_FOR_MODE["subagent"])
        self.assertEqual(res_claude["agent"], "dl0001-claude-opus")

        # Semantic tab label dl: <title>, focus=False by default, zero tab_focus calls
        tc = self.herdr.calls_named("tab_create")[-1]
        self.assertEqual(tc[3], "dl: demo")
        self.assertFalse(tc[5])
        self.assertEqual(self.herdr.calls_named("tab_focus"), [])

        # Clean interactive env: no HERDR_REVIEW_RUN, HERDR_REVIEW_AGENT, or GIT_OPTIONAL_LOCKS
        tab_env = tc[4]
        for forbidden in ("HERDR_REVIEW_RUN", exclusive.AGENT_ENV, "GIT_OPTIONAL_LOCKS"):
            self.assertNotIn(forbidden, tab_env)
        self.assertEqual(tab_env["HERDR_REVIEW_CONFIG"], "/etc/custom-herdr.yaml")
        self.assertEqual(tab_env["XDG_CONFIG_HOME"], "/tmp/xdg-custom")
        self.assertEqual(tab_env["ANTHROPIC_AUTH_TOKEN"], "s3cret-token-value")
        self.assertEqual(tab_env["CUSTOM_FLAG"], "yes")

        # Claude keeps unified session --settings and drops redundant --add-dir inside runs_dir
        start_call = self.herdr.calls_named("agent_start")[-1]
        self.assertEqual(start_call[1], "dl0001-claude-opus")
        self.assertEqual(start_call[2], "claude")
        start_args = start_call[4]
        self.assertEqual(start_args[0], "--settings")
        claude_settings = json.loads(start_args[1])
        self.assertTrue(claude_settings["enableAllProjectMcpServers"])
        self.assertEqual(claude_settings["attribution"]["commit"], "")
        self.assertEqual(claude_settings["permissions"]["additionalDirectories"], [str(self.runs_dir.resolve())])
        self.assertNotIn("--add-dir", start_args)

        # Inline instructions staged with mode 0o600 and referenced in handoff.md
        staged_instr = run_dir / "docs" / "instructions.md"
        self.assertTrue(staged_instr.is_file())
        self.assertEqual(stat.S_IMODE(staged_instr.stat().st_mode), 0o600)
        self.assertEqual(staged_instr.read_text(encoding="utf-8"), "Keep commit history clean.\n")
        handoff = (run_dir / "handoff.md").read_text(encoding="utf-8")
        self.assertNotIn("{", handoff)
        self.assertIn(str(staged_instr), handoff)
        self.assertIn("superpowers:subagent-driven-development", handoff)

        # Prompt delivered via terminal.md pointing at handoff.md
        prompt_call = self.herdr.calls_named("agent_prompt")[-1]
        self.assertEqual(prompt_call[1], "dl0001-claude-opus")
        self.assertEqual(prompt_call[2], f"Read {run_dir / 'handoff.md'} and follow it exactly.")
        self.assertEqual(prompt_call[3], "working")

        # status.json & run.json recorded properly
        st = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st["phase"], "delegated")
        self.assertEqual(st["run_kind"], "delegate")
        self.assertEqual(st["mode"], "subagent")
        self.assertEqual(st["agents"]["dl0001-claude-opus"]["role"], "delegate")
        self.assertEqual(st["agents"]["dl0001-claude-opus"]["state"], "working")
        self.assertTrue(st["agents"]["dl0001-claude-opus"]["prompted"])
        self.assertIsNone(st["agents"]["dl0001-claude-opus"]["result_file"])

        # latest-delegate updated; latest untouched!
        self.assertEqual(os.readlink(project_dir / "latest-delegate"), run_dir.name)
        self.assertEqual(os.readlink(project_dir / "latest"), existing_review_target)

        # 2) OpenCode profile: interactive opencode.json, OPENCODE_CONFIG without OPENCODE_DISABLE_PROJECT_CONFIG, --focus
        herdr_oc = FakeHerdr()
        res_oc = launch_delegate(
            DelegateOptions(profile="mimo", mode="native", plan=str(self.plan), focus=True),
            self.cfg, herdr_oc, self.env, self.repo, self.runner, which=which_ok, run_id="dl0002",
        )
        oc_dir = Path(res_oc["run_dir"])
        oc_json = json.loads((oc_dir / OPENCODE_CONFIG_NAME).read_text(encoding="utf-8"))
        self.assertEqual(oc_json, opencode_config(oc_dir, interactive=True))
        self.assertNotIn("question", oc_json["permission"])
        self.assertNotIn("read", oc_json["permission"])
        self.assertEqual(oc_json["permission"]["external_directory"], {f"{oc_dir}/*": "allow"})

        oc_tc = herdr_oc.calls_named("tab_create")[-1]
        self.assertEqual(oc_tc[3], "dl: demo")
        oc_env = oc_tc[4]
        self.assertEqual(oc_env["OPENCODE_CONFIG"], str(oc_dir / OPENCODE_CONFIG_NAME))
        self.assertNotIn("OPENCODE_DISABLE_PROJECT_CONFIG", oc_env)
        for forbidden in ("HERDR_REVIEW_RUN", exclusive.AGENT_ENV, "GIT_OPTIONAL_LOCKS"):
            self.assertNotIn(forbidden, oc_env)
        self.assertEqual(herdr_oc.calls_named("tab_focus"), [("tab_focus", res_oc["tab"])])
        self.assertIn("--standalone", herdr_oc.calls_named("agent_start")[-1][4])
        self.assertIn("superpowers:executing-plans", (oc_dir / "handoff.md").read_text(encoding="utf-8"))

        # 3) agy profile: delegate_rules merged into permissions.allow, agy-delegate.md rendered into handoff.md
        herdr_agy = FakeHerdr()
        clock_agy = FakeClock()
        res_agy = launch_delegate(
            DelegateOptions(profile="agy-dl", mode="subagent", plan=str(self.plan)),
            self.cfg, herdr_agy, self.env, self.repo, self.runner, which=which_ok, run_id="dl0003",
            clock=clock_agy, sleep=clock_agy.sleep,
        )
        agy_dir = Path(res_agy["run_dir"])
        agy_settings = json.loads(agy.settings_path(agy_dir, "dl0003-agy-dl").read_text(encoding="utf-8"))
        allow = agy_settings["permissions"]["allow"]
        self.assertIn("command(git status)", allow)
        for rule in agy.delegate_rules(self.runner):
            self.assertIn(rule, allow)
        self.assertEqual(agy_settings["permissions"]["deny"], ["command(rm -rf /)"])
        self.assertNotIn("command(herdr agent read)", allow)
        self.assertFalse(any("exclusive" in r for r in allow))
        agy_handoff = (agy_dir / "handoff.md").read_text(encoding="utf-8")
        self.assertNotIn("{", agy_handoff)
        self.assertIn("## Antigravity CLI", agy_handoff)
        self.assertIn("BypassSandbox: true", agy_handoff)
        self.assertIn("Mandatory propagation to subagents", agy_handoff)

        # 4) Codex profile: codex-delegate.md rendered into handoff.md
        herdr_cdx = FakeHerdr()
        res_cdx = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, herdr_cdx, self.env, self.repo, self.runner, which=which_ok, run_id="dl0004",
        )
        cdx_handoff = (Path(res_cdx["run_dir"]) / "handoff.md").read_text(encoding="utf-8")
        self.assertNotIn("{", cdx_handoff)
        self.assertIn("## Codex CLI", cdx_handoff)
        self.assertIn("herdr UNIX socket", cdx_handoff)

        # latest-delegate now points at dl0004; latest STILL untouched!
        self.assertEqual(os.readlink(project_dir / "latest-delegate"), Path(res_cdx["run_dir"]).name)
        self.assertEqual(os.readlink(project_dir / "latest"), existing_review_target)

    def test_external_plan_keeps_canonical_path_and_stages_fallback(self):
        # External plan + external design + external context + external instructions_file
        ext = self.root / "external-plans"
        ext.mkdir()
        ext_plan = ext / "my-plan.md"
        ext_plan.write_text("# External Plan\n", encoding="utf-8")
        ext_design = ext / "my-design.md"
        ext_design.write_text("# External Design\n", encoding="utf-8")
        ext_context = ext / "context.md"
        ext_context.write_text("Settled: keep API stable.\n", encoding="utf-8")
        ext_instr = ext / "instructions.md"
        ext_instr.write_text("Run full tests before finishing.\n", encoding="utf-8")

        res_ext = launch_delegate(
            DelegateOptions(
                profile="codex",
                mode="subagent",
                plan=str(ext_plan),
                design=str(ext_design),
                context_file=str(ext_context),
                instructions_file=str(ext_instr),
            ),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlex01",
        )
        ext_dir = Path(res_ext["run_dir"])
        staged_plan = ext_dir / "docs" / "plan.md"
        self.assertTrue(staged_plan.is_file())
        self.assertEqual(staged_plan.read_text(encoding="utf-8"), "# External Plan\n")
        self.assertEqual(stat.S_IMODE(staged_plan.stat().st_mode), 0o600)
        staged_instr = ext_dir / "docs" / "instructions.md"
        self.assertTrue(staged_instr.is_file())
        self.assertEqual(stat.S_IMODE(staged_instr.stat().st_mode), 0o600)

        ext_handoff = (ext_dir / "handoff.md").read_text(encoding="utf-8")
        self.assertIn(f"**Canonical plan path:** `{os.path.abspath(ext_plan)}`", ext_handoff)
        self.assertIn(f"Always use `{os.path.abspath(ext_plan)}` as the canonical plan path identifier", ext_handoff)
        self.assertIn(f"**Plan read fallback:** {staged_plan}", ext_handoff)
        self.assertNotIn(f"**Plan read fallback:** `{staged_plan}`", ext_handoff)
        self.assertIn(f"**Design document:** {ext_dir / 'docs' / 'design.md'} (staged copy of {ext_design.resolve()})", ext_handoff)
        self.assertIn(f"**Session context:** {ext_dir / 'docs' / 'context.md'} (staged copy of {ext_context.resolve()})", ext_handoff)
        self.assertIn(f"**Additional instructions:** {staged_instr} (staged copy of {ext_instr.resolve()})", ext_handoff)
        self.assertNotIn("{", ext_handoff)

        run_meta = json.loads((ext_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_meta["docs"]["plan"]["canonical"], os.path.abspath(ext_plan))
        self.assertEqual(run_meta["docs"]["plan"]["original"], str(ext_plan.resolve()))
        self.assertEqual(run_meta["docs"]["plan"]["staged"], str(staged_plan))

        # External plan reached through a symlinked directory keeps the symlinked path as canonical
        real_dir = self.root / "real-claude-plans"
        real_dir.mkdir()
        real_plan = real_dir / "sym-plan.md"
        real_plan.write_text("# Symlinked Plan\n", encoding="utf-8")
        link_dir = self.root / "symlinked-claude"
        link_dir.symlink_to(real_dir)
        sym_plan = link_dir / "sym-plan.md"

        herdr_sym = FakeHerdr()
        res_sym = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(sym_plan)),
            self.cfg, herdr_sym, self.env, self.repo, self.runner, which=which_ok, run_id="dlsy01",
        )
        sym_dir = Path(res_sym["run_dir"])
        sym_meta = json.loads((sym_dir / "run.json").read_text(encoding="utf-8"))
        expected_canonical = os.path.abspath(sym_plan)
        self.assertEqual(sym_meta["docs"]["plan"]["canonical"], expected_canonical)
        self.assertIn("symlinked-claude", sym_meta["docs"]["plan"]["canonical"])
        self.assertNotIn("real-claude-plans", sym_meta["docs"]["plan"]["canonical"])
        self.assertEqual(sym_meta["docs"]["plan"]["original"], str(real_plan.resolve()))
        self.assertEqual(sym_meta["docs"]["plan"]["staged"], str(sym_dir / "docs" / "plan.md"))
        self.assertEqual((sym_dir / "docs" / "plan.md").read_text(encoding="utf-8"), "# Symlinked Plan\n")
        sym_handoff = (sym_dir / "handoff.md").read_text(encoding="utf-8")
        self.assertIn(f"**Canonical plan path:** `{expected_canonical}`", sym_handoff)

        # In-repo plan: canonical path is repo-relative POSIX string, NOT staged, fallback explicitly says none
        herdr2 = FakeHerdr()
        res_in = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, herdr2, self.env, self.repo, self.runner, which=which_ok, run_id="dlin01",
        )
        in_dir = Path(res_in["run_dir"])
        self.assertFalse((in_dir / "docs" / "plan.md").exists())
        in_handoff = (in_dir / "handoff.md").read_text(encoding="utf-8")
        self.assertIn("**Canonical plan path:** `docs/superpowers/plans/2026-12-03-demo.md`", in_handoff)
        self.assertIn("**Plan read fallback:** (none — plan is inside the workspace)", in_handoff)
        self.assertIn("**Design document:** (not provided)", in_handoff)
        self.assertIn("**Session context:** (not provided)", in_handoff)
        self.assertIn("**Additional instructions:** (not provided)", in_handoff)

    def test_startup_failure_aborts_leaves_tab_open_and_preserves_latest_delegate(self):
        project_dir = self.runs_dir / project_slug(self.repo)
        project_dir.mkdir(parents=True)
        prev_target = "20261203-080000-dlprev"
        (project_dir / "latest-delegate").symlink_to(prev_target)

        # Case 1: Refused Claude MCP approval dialog
        herdr_mcp = FakeHerdr()
        herdr_mcp.screens["dlmcp1-claude-opus"] = (
            "2 new MCP servers found in this project:\n"
            "  • atlassian\n"
            "  • context7\n"
            "❯ 1. Use all project MCP servers\n"
            "  2. Continue without\n"
        )
        with self.assertRaises(DelegateError) as ctx:
            launch_delegate(
                DelegateOptions(profile="claude-opus", mode="subagent", plan=str(self.plan)),
                self.cfg, herdr_mcp, self.env, self.repo, self.runner, which=which_ok, run_id="dlmcp1",
            )
        msg = str(ctx.exception)
        self.assertIn("Run directory:", msg)
        self.assertEqual(herdr_mcp.calls_named("tab_close"), [])
        self.assertEqual(herdr_mcp.calls_named("agent_prompt"), [])
        self.assertEqual(os.readlink(project_dir / "latest-delegate"), prev_target)

        mcp_runs = [d for d in project_dir.iterdir() if not d.is_symlink() and d.name.endswith("-dlmcp1")]
        self.assertEqual(len(mcp_runs), 1)
        st = json.loads((mcp_runs[0] / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st["phase"], "aborted")
        self.assertIn("MCP", st["abort_reason"])

        # Case 2: Codex startup update screen
        herdr_cdx = FakeHerdr()
        herdr_cdx.start_errors["dlcdx1-codex"] = ("agent_not_ready", "startup screen")
        herdr_cdx.screens["dlcdx1-codex"] = (
            "✨ Update available! 0.1.0 -> 0.2.0\n"
            "› 1. Update now (runs `npm install -g @openai/codex`)\n"
            "  2. Skip\n"
        )
        with self.assertRaises(DelegateError) as ctx2:
            launch_delegate(
                DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
                self.cfg, herdr_cdx, self.env, self.repo, self.runner, which=which_ok, run_id="dlcdx1",
            )
        msg2 = str(ctx2.exception)
        self.assertIn("Run directory:", msg2)
        self.assertIn("update", msg2.lower())
        self.assertEqual(herdr_cdx.calls_named("tab_close"), [])
        self.assertEqual(herdr_cdx.calls_named("agent_prompt"), [])
        self.assertEqual(os.readlink(project_dir / "latest-delegate"), prev_target)

        cdx_runs = [d for d in project_dir.iterdir() if not d.is_symlink() and d.name.endswith("-dlcdx1")]
        self.assertEqual(len(cdx_runs), 1)
        st2 = json.loads((cdx_runs[0] / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st2["phase"], "aborted")
        self.assertIn("Codex", st2["abort_reason"])

    def test_finish_from_delegated_and_aborted_records_commits_and_never_closes_tab(self):
        self.cfg.settings.close_agents_on_finish = True

        # 1) Finish from "delegated" with new commits made on the branch
        res = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlfn01",
        )
        run_dir = Path(res["run_dir"])
        run_meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertTrue(run_meta["close_agents_on_finish"])

        # Make two commits during delegated execution
        (self.repo / "feat1.txt").write_text("one\n", encoding="utf-8")
        git(self.repo, "add", "feat1.txt")
        git(self.repo, "commit", "-q", "-m", "feat: step 1")
        h1 = git(self.repo, "rev-parse", "--short", "HEAD")

        (self.repo / "feat2.txt").write_text("two\n", encoding="utf-8")
        git(self.repo, "add", "feat2.txt")
        git(self.repo, "commit", "-q", "-m", "feat: step 2")
        h2 = git(self.repo, "rev-parse", "--short", "HEAD")

        wf = self.make_workflow(run_dir)
        wf.notify("herdr-review: нужен ответ", body="Уточните формат", sound="request")
        self.assertEqual(self.herdr.tab_labels[res["tab"]], "dl: demo ❓")

        fin = wf.finish()
        self.assertEqual(fin, {"phase": "finished", "commits": [h2, h1], "closed": []})
        self.assertEqual(self.herdr.calls_named("tab_close"), [])
        self.assertEqual(self.herdr.tab_labels[res["tab"]], "dl: demo ✓")

        notifs = self.herdr.calls_named("notification_show")
        self.assertEqual(
            notifs[-1],
            ("notification_show", "herdr-review: план выполнен", "demo (codex): готово, коммитов 2", "done"),
        )
        st = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st["phase"], "finished")
        self.assertEqual(st["commits"], [h2, h1])
        self.assertFalse(st["waiting_for_user"])
        self.assertEqual(st["agents"]["dlfn01-codex"]["state"], "done")
        self.assertIsNotNone(st["finished_at"])

        # Finishing again from "finished" must raise RunnerError
        with self.assertRaises(RunnerError):
            wf.finish()

        # 2) Finish from "aborted" (manual prompt recovery after launch stall)
        herdr2 = FakeHerdr()
        herdr2.prompt_errors["dlfn02-codex"] = ("agent_prompt_stalled", "stalled")
        # Force second retry to stall too so launch aborts
        orig_prompt = herdr2.agent_prompt

        def always_stall(name, text, until=None, timeout_ms=None):
            herdr2.calls.append(("agent_prompt", name, text, until, timeout_ms))
            return HerdrResult(False, 1, error_code="agent_prompt_stalled", message="stalled")

        herdr2.agent_prompt = always_stall
        with self.assertRaises(DelegateError):
            launch_delegate(
                DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
                self.cfg, herdr2, self.env, self.repo, self.runner, which=which_ok, run_id="dlfn02",
            )
        herdr2.agent_prompt = orig_prompt
        project_dir = self.runs_dir / project_slug(self.repo)
        aborted_dir = [d for d in project_dir.iterdir() if not d.is_symlink() and d.name.endswith("-dlfn02")][0]
        aborted_st_before = json.loads((aborted_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(aborted_st_before["phase"], "aborted")
        self.assertIsNotNone(aborted_st_before["abort_reason"])

        (self.repo / "feat3.txt").write_text("three\n", encoding="utf-8")
        git(self.repo, "add", "feat3.txt")
        git(self.repo, "commit", "-q", "-m", "feat: recovered")
        h3 = git(self.repo, "rev-parse", "--short", "HEAD")

        wf2 = self.make_workflow(aborted_dir, herdr=herdr2)
        fin2 = wf2.finish()
        self.assertEqual(fin2, {"phase": "finished", "commits": [h3], "closed": []})
        self.assertEqual(herdr2.calls_named("tab_close"), [])
        self.assertEqual(herdr2.tab_labels["w1:t2"], "dl: demo ✓")
        aborted_st_after = json.loads((aborted_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(aborted_st_after["phase"], "finished")
        self.assertIsNone(aborted_st_after["abort_reason"])

        # 3) Non-git workspace finish skips _log_commits and never closes tab
        plain_dir = self.root / "plain-app"
        plain_dir.mkdir()
        plain_plan = plain_dir / "plan.md"
        plain_plan.write_text("# Plain Plan\n", encoding="utf-8")
        herdr3 = FakeHerdr()
        res3 = launch_delegate(
            DelegateOptions(profile="codex", mode="native", plan=str(plain_plan)),
            self.cfg, herdr3, self.env, plain_dir, self.runner, which=which_ok, run_id="dlfn03",
        )
        wf3 = self.make_workflow(Path(res3["run_dir"]), herdr=herdr3)
        with mock.patch.object(DelegateWorkflow, "_log_commits", side_effect=AssertionError("must not call _log_commits")):
            fin3 = wf3.finish()
        self.assertEqual(fin3, {"phase": "finished", "commits": [], "closed": []})
        self.assertEqual(herdr3.calls_named("tab_close"), [])

    def test_fail_marks_failed_keeps_cross_label_and_notifies(self):
        res = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlfl01",
        )
        run_dir = Path(res["run_dir"])
        wf = self.make_workflow(run_dir)

        # First set waiting_for_user + ❓ to confirm fail() clears it and replaces with ✗
        wf.notify("herdr-review: нужен ответ", body="question", sound="request")
        self.assertTrue(json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["waiting_for_user"])
        self.assertEqual(self.herdr.tab_labels[res["tab"]], "dl: demo ❓")

        # Unknown agent name must raise RunnerError without changing phase
        with self.assertRaises(RunnerError):
            wf.fail("dlfl01-wrong", "bad name")
        self.assertEqual(json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["phase"], "delegated")

        reason = "superpowers unavailable: superpowers:subagent-driven-development"
        out = wf.fail("dlfl01-codex", reason)
        self.assertEqual(out["name"], "dlfl01-codex")
        self.assertEqual(out["state"], "failed")
        self.assertEqual(out["phase"], "failed")

        st = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st["phase"], "failed")
        self.assertFalse(st["waiting_for_user"])
        self.assertEqual(st["agents"]["dlfl01-codex"]["state"], "failed")
        self.assertEqual(st["agents"]["dlfl01-codex"]["reason"], reason)
        self.assertIsNotNone(st["finished_at"])

        # Tab label stays ✗ (never overwritten with ❓) and notification sent with sound="done"
        self.assertEqual(self.herdr.tab_labels[res["tab"]], "dl: demo ✗")
        self.assertEqual(
            self.herdr.calls_named("notification_show")[-1],
            ("notification_show", "herdr-review: ошибка делегирования", f"demo (codex): {reason}", "done"),
        )

        # Calling fail() again or finish() after failed must raise RunnerError
        with self.assertRaises(RunnerError):
            wf.fail("dlfl01-codex", "again")
        with self.assertRaises(RunnerError):
            wf.finish()

        # fail() is also accepted from "aborted" (manual recovery after launch stall)
        herdr2 = FakeHerdr()
        res2 = launch_delegate(
            DelegateOptions(profile="codex", mode="native", plan=str(self.plan)),
            self.cfg, herdr2, self.env, self.repo, self.runner, which=which_ok, run_id="dlfl02",
        )
        run_dir2 = Path(res2["run_dir"])
        wf2 = self.make_workflow(run_dir2, herdr=herdr2)
        # notify with sound="done" does not set waiting_for_user or ❓
        wf2.notify("herdr-review: info", body="working", sound="done")
        self.assertFalse(json.loads((run_dir2 / "status.json").read_text(encoding="utf-8"))["waiting_for_user"])
        self.assertEqual(herdr2.tab_labels[res2["tab"]], "dl: demo")

        wf2.status.set("abort_reason", "manual stall")
        wf2.status.set_phase("aborted", allowed_phases=wf2.spec.phases)
        out2 = wf2.fail("dlfl02-codex", "superpowers unavailable: superpowers:executing-plans")
        self.assertEqual(out2["phase"], "failed")
        self.assertEqual(herdr2.tab_labels[res2["tab"]], "dl: demo ✗")
        st2 = json.loads((run_dir2 / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st2["phase"], "failed")
        self.assertIsNone(st2["abort_reason"])

    def test_status_refresh_does_not_overwrite_finish_or_fail(self):
        res = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlst01",
        )
        run_dir = Path(res["run_dir"])
        status_path = run_dir / "status.json"
        log_path = run_dir / "runner.log"

        # 1) Read-only live_agent_view while delegated leaves status.json, runner.log, and tab labels untouched
        wf_reader = self.make_workflow(run_dir)
        before_status = status_path.read_text(encoding="utf-8")
        before_log = log_path.read_text(encoding="utf-8")
        self.herdr.agent_status["dlst01-codex"] = ["blocked"]
        view = wf_reader.live_agent_view("dlst01-codex", self.env)
        self.assertEqual(view, {"state": "blocked", "reason": None, "background": None})
        self.assertEqual(status_path.read_text(encoding="utf-8"), before_status)
        self.assertEqual(log_path.read_text(encoding="utf-8"), before_log)
        self.assertEqual(self.herdr.tab_labels[res["tab"]], "dl: demo")

        # 2) Concurrent finish() lands while wf_reader holds old snapshot; live_agent_view does NOT overwrite finish
        wf_finisher = self.make_workflow(run_dir)
        wf_finisher.finish()
        finished_bytes = status_path.read_text(encoding="utf-8")
        self.assertEqual(json.loads(finished_bytes)["phase"], "finished")

        self.herdr.agent_status["dlst01-codex"] = ["idle"]
        view2 = wf_reader.live_agent_view("dlst01-codex", self.env)
        self.assertEqual(view2, {"state": "idle", "reason": None, "background": None})
        self.assertEqual(status_path.read_text(encoding="utf-8"), finished_bytes)

        # 3) Concurrent fail() lands while reader holds old snapshot; live_agent_view does NOT overwrite fail
        herdr2 = FakeHerdr()
        res2 = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, herdr2, self.env, self.repo, self.runner, which=which_ok, run_id="dlst02",
        )
        run_dir2 = Path(res2["run_dir"])
        wf_reader2 = self.make_workflow(run_dir2, herdr=herdr2)
        wf_failer = self.make_workflow(run_dir2, herdr=herdr2)
        wf_failer.fail("dlst02-codex", "superpowers missing")
        failed_bytes = (run_dir2 / "status.json").read_text(encoding="utf-8")
        self.assertEqual(json.loads(failed_bytes)["phase"], "failed")

        herdr2.agent_status["dlst02-codex"] = ["gone"]
        view3 = wf_reader2.live_agent_view("dlst02-codex", self.env)
        self.assertEqual(view3, {"state": "gone", "reason": "agent exited", "background": None})
        self.assertEqual((run_dir2 / "status.json").read_text(encoding="utf-8"), failed_bytes)

    def test_close_handles_already_gone_tab_without_force(self):
        # 1) phase == "delegated", tab already gone (tab_get -> tab_not_found)
        res = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlcl01",
        )
        run_dir = Path(res["run_dir"])
        tab_id = res["tab"]
        wf = self.make_workflow(run_dir)

        # While tab is still alive, close(force=False) refuses
        with self.assertRaises(RunnerError) as ctx:
            wf.close(force=False, environ=self.env)
        self.assertIn("--force", str(ctx.exception))
        self.assertEqual(json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["phase"], "delegated")

        # Simulate tab manually closed by user / crashed
        del self.herdr.tab_labels[tab_id]

        # Wrong herdr session must still be refused BEFORE modifying status.json
        with self.assertRaises(RunnerError):
            wf.close(force=False, environ={"HERDR_SESSION": "other", "HERDR_SOCKET_PATH": "/tmp/other.sock"})
        self.assertEqual(json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["phase"], "delegated")

        # Same herdr session: marks aborted cleanly without --force, marks worker gone without renaming vanished tab,
        # and reports already_closed: [tab_id]
        self.herdr.calls.clear()
        closed = wf.close(force=False, environ=self.env)
        self.assertEqual(closed["closed"], [])
        self.assertEqual(closed["already_closed"], [tab_id])
        self.assertEqual(closed["failed"], {})
        self.assertEqual(self.herdr.calls_named("tab_rename"), [])
        st = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st["phase"], "aborted")
        self.assertEqual(st["abort_reason"], "tab already closed")
        self.assertFalse(st["waiting_for_user"])
        self.assertEqual(st["agents"]["dlcl01-codex"]["state"], "gone")
        self.assertEqual(st["agents"]["dlcl01-codex"]["reason"], "tab already closed")

        # 2) Closing a failed run preserves phase == "failed" even with force=True
        herdr2 = FakeHerdr()
        res2 = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, herdr2, self.env, self.repo, self.runner, which=which_ok, run_id="dlcl02",
        )
        run_dir2 = Path(res2["run_dir"])
        wf2 = self.make_workflow(run_dir2, herdr=herdr2)
        wf2.fail("dlcl02-codex", "missing skill")
        closed2 = wf2.close(force=True, environ=self.env)
        self.assertEqual(closed2["closed"], [res2["tab"]])
        self.assertEqual(json.loads((run_dir2 / "status.json").read_text(encoding="utf-8"))["phase"], "failed")

        # 3) Closing a live delegated run with force=True closes tab and marks aborted
        herdr3 = FakeHerdr()
        res3 = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, herdr3, self.env, self.repo, self.runner, which=which_ok, run_id="dlcl03",
        )
        run_dir3 = Path(res3["run_dir"])
        wf3 = self.make_workflow(run_dir3, herdr=herdr3)
        closed3 = wf3.close(force=True, environ=self.env)
        self.assertEqual(closed3["closed"], [res3["tab"]])
        st3 = json.loads((run_dir3 / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st3["phase"], "aborted")
        self.assertEqual(st3["abort_reason"], "closed with --force")

    def test_unsupported_review_methods_raise_runner_error(self):
        res = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlun01",
        )
        wf = self.make_workflow(Path(res["run_dir"]))
        for fn in (wf.start_reviewers, wf.start_fixer, wf.collect, wf.autodecide):
            with self.subTest(method=fn.__name__), self.assertRaises(RunnerError):
                fn()
        for bad_phase in ("failed", "finished", "aborted", "reviewing", "fixing"):
            with self.subTest(phase=bad_phase), self.assertRaises(RunnerError):
                wf.phase(bad_phase)

    def test_prompt_without_file_reads_handoff_md(self):
        res = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlpr01",
        )
        run_dir = Path(res["run_dir"])
        wf = self.make_workflow(run_dir)
        self.herdr.calls.clear()
        wf.prompt("dlpr01-codex")
        prompts = self.herdr.calls_named("agent_prompt")
        self.assertEqual(len(prompts), 1)
        self.assertEqual(prompts[0][1], "dlpr01-codex")
        self.assertEqual(prompts[0][2], f"Read {run_dir / 'handoff.md'} and follow it exactly.")

    def test_phase_clears_waiting_question_mark_label(self):
        res = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlph01",
        )
        run_dir = Path(res["run_dir"])
        wf = self.make_workflow(run_dir)
        wf.notify("herdr-review: нужен ответ", body="Уточните", sound="request")
        self.assertEqual(self.herdr.tab_labels[res["tab"]], "dl: demo ❓")
        self.assertTrue(json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["waiting_for_user"])

        out = wf.phase("delegated")
        self.assertEqual(out, {"phase": "delegated"})
        self.assertEqual(self.herdr.tab_labels[res["tab"]], "dl: demo")
        self.assertFalse(json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["waiting_for_user"])

    def test_unborn_head_git_repo_launch_and_finish_with_and_without_commits(self):
        # 1) Unborn HEAD repo: launch succeeds (branch="main", head=None), commits made on main are listed by finish().
        unborn1 = self.root / "unborn-commits"
        unborn1.mkdir()
        git(unborn1, "init", "-q", "-b", "main")
        git(unborn1, "config", "user.email", "t@example.com")
        git(unborn1, "config", "user.name", "T")
        plan1 = unborn1 / "plan.md"
        plan1.write_text("# Plan\n", encoding="utf-8")

        res1 = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(plan1)),
            self.cfg, self.herdr, self.env, unborn1, self.runner, which=which_ok, run_id="dlub01",
        )
        run_dir1 = Path(res1["run_dir"])
        meta1 = json.loads((run_dir1 / "run.json").read_text(encoding="utf-8"))
        self.assertTrue(meta1["is_git"])
        self.assertEqual(meta1["branch"], "main")
        self.assertIsNone(meta1["head"])

        (unborn1 / "f1.txt").write_text("1\n", encoding="utf-8")
        git(unborn1, "add", "f1.txt")
        git(unborn1, "commit", "-q", "-m", "initial")
        h1 = git(unborn1, "rev-parse", "--short", "HEAD")

        (unborn1 / "f2.txt").write_text("2\n", encoding="utf-8")
        git(unborn1, "add", "f2.txt")
        git(unborn1, "commit", "-q", "-m", "second")
        h2 = git(unborn1, "rev-parse", "--short", "HEAD")

        fin1 = self.make_workflow(run_dir1).finish()
        self.assertEqual(fin1, {"phase": "finished", "commits": [h2, h1], "closed": []})

        # 2) Unborn HEAD repo with still 0 commits at finish() -> commits: []
        unborn2 = self.root / "unborn-empty"
        unborn2.mkdir()
        git(unborn2, "init", "-q", "-b", "main")
        plan2 = unborn2 / "plan.md"
        plan2.write_text("# Plan 2\n", encoding="utf-8")

        herdr2 = FakeHerdr()
        res2 = launch_delegate(
            DelegateOptions(profile="codex", mode="native", plan=str(plan2)),
            self.cfg, herdr2, self.env, unborn2, self.runner, which=which_ok, run_id="dlub02",
        )
        fin2 = self.make_workflow(Path(res2["run_dir"]), herdr=herdr2).finish()
        self.assertEqual(fin2, {"phase": "finished", "commits": [], "closed": []})

        # 3) Unborn HEAD repo where branch was switched before finish() -> commits: []
        unborn3 = self.root / "unborn-switched"
        unborn3.mkdir()
        git(unborn3, "init", "-q", "-b", "main")
        git(unborn3, "config", "user.email", "t@example.com")
        git(unborn3, "config", "user.name", "T")
        plan3 = unborn3 / "plan.md"
        plan3.write_text("# Plan 3\n", encoding="utf-8")

        herdr3 = FakeHerdr()
        res3 = launch_delegate(
            DelegateOptions(profile="codex", mode="native", plan=str(plan3)),
            self.cfg, herdr3, self.env, unborn3, self.runner, which=which_ok, run_id="dlub03",
        )
        git(unborn3, "checkout", "-q", "-b", "other")
        (unborn3 / "x.txt").write_text("x\n", encoding="utf-8")
        git(unborn3, "add", "x.txt")
        git(unborn3, "commit", "-q", "-m", "on other branch")
        fin3 = self.make_workflow(Path(res3["run_dir"]), herdr=herdr3).finish()
        self.assertEqual(fin3, {"phase": "finished", "commits": [], "closed": []})

    def test_fail_during_launch_agent_prompt_is_accepted_and_preserved(self):
        project_dir = self.runs_dir / project_slug(self.repo)
        herdr = FakeHerdr()
        orig_prompt = herdr.agent_prompt
        fail_result: dict = {}

        def prompt_triggers_fail(name, text, until=None, timeout_ms=None):
            runs = [d for d in project_dir.iterdir() if not d.is_symlink() and d.name.endswith("-dlrf01")]
            self.assertEqual(len(runs), 1)
            run_dir = runs[0]
            # Still in 'starting' phase when the agent runs `run fail` immediately after receiving the prompt.
            self.assertEqual(json.loads((run_dir / "status.json").read_text(encoding="utf-8"))["phase"], "starting")
            wf = self.make_workflow(run_dir, herdr=herdr)
            fail_result.update(wf.fail(name, "superpowers unavailable: superpowers:subagent-driven-development"))
            return orig_prompt(name, text, until=until, timeout_ms=timeout_ms)

        herdr.agent_prompt = prompt_triggers_fail
        res = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlrf01",
        )
        self.assertEqual(fail_result["phase"], "failed")
        self.assertEqual(res["phase"], "failed")
        run_dir = Path(res["run_dir"])
        st = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st["phase"], "failed")
        self.assertEqual(st["agents"]["dlrf01-codex"]["state"], "failed")
        self.assertEqual(st["agents"]["dlrf01-codex"]["reason"], "superpowers unavailable: superpowers:subagent-driven-development")
        self.assertIsNotNone(st["finished_at"])
        self.assertIn("run moved to phase failed before the launch finished; left as is", (run_dir / "runner.log").read_text(encoding="utf-8"))

    def test_start_single_tab_agent_failure_after_run_fail_preserves_failed_phase(self):
        project_dir = self.runs_dir / project_slug(self.repo)
        herdr = FakeHerdr()

        def prompt_fails_after_run_fail(name, text, until=None, timeout_ms=None):
            herdr.calls.append(("agent_prompt", name, text, until, timeout_ms))
            runs = [d for d in project_dir.iterdir() if not d.is_symlink() and d.name.endswith("-dlrf02")]
            self.assertEqual(len(runs), 1)
            wf = self.make_workflow(runs[0], herdr=herdr)
            wf.fail(name, "superpowers unavailable: superpowers:subagent-driven-development")
            return HerdrResult(False, 1, error_code="herdr_failed", message="agent exited early")

        herdr.agent_prompt = prompt_fails_after_run_fail
        with self.assertRaises(DelegateError):
            launch_delegate(
                DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
                self.cfg, herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlrf02",
            )
        runs = [d for d in project_dir.iterdir() if not d.is_symlink() and d.name.endswith("-dlrf02")]
        self.assertEqual(len(runs), 1)
        st = json.loads((runs[0] / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st["phase"], "failed")
        self.assertIsNone(st["abort_reason"])
        self.assertEqual(st["agents"]["dlrf02-codex"]["state"], "failed")

    def test_finish_rejects_and_preserves_failed_when_concurrent_fail_lands(self):
        res = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlrc01",
        )
        run_dir = Path(res["run_dir"])
        wf_finish = self.make_workflow(run_dir)
        wf_fail = self.make_workflow(run_dir)

        def fail_mid_finish():
            wf_fail.fail("dlrc01-codex", "superpowers unavailable")
            return ["abc1234"]

        with mock.patch.object(wf_finish, "_log_commits", side_effect=fail_mid_finish):
            with self.assertRaisesRegex(RunnerError, "it is in phase 'failed' now"):
                wf_finish.finish()

        st = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st["phase"], "failed")
        self.assertEqual(st["agents"]["dlrc01-codex"]["state"], "failed")
        self.assertEqual(st["commits"], [])
        self.assertEqual(self.herdr.tab_labels[res["tab"]], "dl: demo ✗")

    def test_close_on_gone_tab_preserves_concurrent_finish(self):
        res = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlrc02",
        )
        run_dir = Path(res["run_dir"])
        tab_id = res["tab"]
        del self.herdr.tab_labels[tab_id]

        wf_close = self.make_workflow(run_dir)
        wf_finish = self.make_workflow(run_dir)
        orig_check_tab = wf_close._check_tab
        triggered = {"done": False}

        def check_tab_with_concurrent_finish(ident, context):
            state = orig_check_tab(ident, context)
            if not triggered["done"] and ident == tab_id and state == "gone":
                triggered["done"] = True
                wf_finish.finish()
            return state

        with mock.patch.object(wf_close, "_check_tab", side_effect=check_tab_with_concurrent_finish):
            closed = wf_close.close(force=False, environ=self.env)

        self.assertEqual(closed["already_closed"], [tab_id])
        st = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st["phase"], "finished")
        self.assertEqual(st["agents"]["dlrc02-codex"]["state"], "done")
        self.assertIsNone(st["abort_reason"])

    def test_launch_delegate_forwards_config_env_var_refs_and_launch_env_overrides(self):
        cfg_path = self.root / "delegate-refs-config.yaml"
        cfg_path.write_text(
            "profiles:\n"
            "  delegate-prof:\n"
            "    kind: claude\n"
            "    args: []\n"
            "    env:\n"
            "      ANTHROPIC_AUTH_TOKEN: '${ZAI_TOKEN}'\n"
            "      SHARED_API_KEY: 'profile-override-value-123456'\n"
            "  other-prof:\n"
            "    kind: codex\n"
            "    args: []\n"
            "    env:\n"
            "      OPENAI_API_KEY: '${OTHER_TOKEN}'\n"
            "      SHARED_API_KEY: '${SHARED_API_KEY}'\n"
            "presets:\n"
            "  default:\n"
            "    reviewers: [delegate-prof]\n"
            "    orchestrator: delegate-prof\n"
            "    fixer: other-prof\n"
            "settings:\n"
            f"  runs_dir: {self.runs_dir}\n",
            encoding="utf-8",
        )
        cfg_path.chmod(0o600)

        launch_env = {
            **self.env,
            "HERDR_REVIEW_CONFIG": str(cfg_path),
            "ZAI_TOKEN": "zai-launch-secret-value-111",
            "OTHER_TOKEN": "other-launch-secret-value-222",
            "SHARED_API_KEY": "shared-launch-secret-value-333",
            "HERDR_REVIEW_RUN": "/old/review/run",
            "HERDR_REVIEW_AGENT": "hr0001-orch",
            "GIT_OPTIONAL_LOCKS": "0",
        }
        cfg = load_config(environ=launch_env)
        herdr = FakeHerdr()
        launch_delegate(
            DelegateOptions(profile="delegate-prof", mode="subagent", plan=str(self.plan)),
            cfg, herdr, launch_env, self.repo, self.runner, which=which_ok, run_id="dlenv1",
        )

        tab_env = herdr.calls_named("tab_create")[-1][4]
        self.assertEqual(tab_env["ZAI_TOKEN"], "zai-launch-secret-value-111")
        self.assertEqual(tab_env["OTHER_TOKEN"], "other-launch-secret-value-222")
        self.assertEqual(tab_env["ANTHROPIC_AUTH_TOKEN"], "zai-launch-secret-value-111")
        self.assertEqual(tab_env["SHARED_API_KEY"], "profile-override-value-123456")
        self.assertEqual(tab_env[LAUNCH_ENV_PREFIX + "SHARED_API_KEY"], "shared-launch-secret-value-333")
        self.assertNotIn(LAUNCH_ENV_PREFIX + "ZAI_TOKEN", tab_env)
        self.assertNotIn(LAUNCH_ENV_PREFIX + "OTHER_TOKEN", tab_env)
        for forbidden in ("HERDR_REVIEW_RUN", exclusive.AGENT_ENV, "GIT_OPTIONAL_LOCKS"):
            self.assertNotIn(forbidden, tab_env)

        reloaded = load_config(environ=launch_environ(tab_env))
        self.assertEqual(reloaded.profiles["delegate-prof"].env["ANTHROPIC_AUTH_TOKEN"], "zai-launch-secret-value-111")
        self.assertEqual(reloaded.profiles["other-prof"].env["OPENAI_API_KEY"], "other-launch-secret-value-222")
        self.assertEqual(reloaded.profiles["other-prof"].env["SHARED_API_KEY"], "shared-launch-secret-value-333")

    def test_relabel_checks_tab_ownership_before_renaming_or_closing(self):
        # (a) & (b) Foreign tab (ID reused by another tab after herdr restart):
        # notify --sound request, phase delegated, and finish must NOT rename it,
        # and a following close must leave it open (`left_open`) without calling tab_close.
        res = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlow01",
        )
        run_dir = Path(res["run_dir"])
        tab_id = res["tab"]
        self.herdr.tab_labels[tab_id] = "user vim session"
        self.herdr.calls.clear()

        wf = self.make_workflow(run_dir)
        wf.notify("herdr-review: нужен ответ", body="Уточните", sound="request")
        wf.phase("delegated")
        fin = wf.finish()
        self.assertEqual(fin["phase"], "finished")
        self.assertEqual(self.herdr.calls_named("tab_rename"), [])
        self.assertEqual(self.herdr.tab_labels[tab_id], "user vim session")

        closed = wf.close(force=False, environ=self.env)
        self.assertEqual(closed["closed"], [])
        self.assertEqual(closed["left_open"], [tab_id])
        self.assertEqual(self.herdr.calls_named("tab_close"), [])
        self.assertEqual(self.herdr.tab_labels[tab_id], "user vim session")
        log_text = (run_dir / "runner.log").read_text(encoding="utf-8")
        self.assertIn(f"relabel: {tab_id} is now labelled 'user vim session', not a tab of this run; not renamed", log_text)
        self.assertIn(f"close: {tab_id} is now labelled 'user vim session', not a tab of this run; left open", log_text)

        # Also verify fail() on a foreign tab does not rename it, and herdr error logs and skips rename.
        herdr_err = FakeHerdr()
        res_err = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, herdr_err, self.env, self.repo, self.runner, which=which_ok, run_id="dlow02",
        )
        run_dir_err = Path(res_err["run_dir"])
        tab_err = res_err["tab"]
        wf_err = self.make_workflow(run_dir_err, herdr=herdr_err)
        herdr_err.calls.clear()
        with mock.patch.object(herdr_err, "tab_get", return_value=HerdrResult(False, 1, error_code="herdr_failed", message="ipc timeout")):
            wf_err.fail("dlow02-codex", "superpowers unavailable")
        self.assertEqual(herdr_err.calls_named("tab_rename"), [])
        self.assertIn(
            f"relabel: cannot check {tab_err}: herdr_failed: ipc timeout; not renamed",
            (run_dir_err / "runner.log").read_text(encoding="utf-8"),
        )

        # (c) On the run's own tab, notify --sound request -> ' ❓', phase delegated -> plain, finish -> ' ✓'.
        herdr_own = FakeHerdr()
        res_own = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, herdr_own, self.env, self.repo, self.runner, which=which_ok, run_id="dlow03",
        )
        tab_own = res_own["tab"]
        wf_own = self.make_workflow(Path(res_own["run_dir"]), herdr=herdr_own)
        wf_own.notify("herdr-review: нужен ответ", body="Уточните", sound="request")
        self.assertEqual(herdr_own.tab_labels[tab_own], "dl: demo ❓")
        wf_own.phase("delegated")
        self.assertEqual(herdr_own.tab_labels[tab_own], "dl: demo")
        wf_own.finish()
        self.assertEqual(herdr_own.tab_labels[tab_own], "dl: demo ✓")

    def test_hints_quote_runner_path_only_when_needed(self):
        safe = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlhs01",
        )
        self.assertEqual(safe["hints"]["status"], f"{self.runner} status --kind delegate")
        self.assertEqual(safe["hints"]["close"], f"{self.runner} close --kind delegate")
        self.assertEqual(safe["hints"]["finish"], f"{self.runner} run finish --run {safe['run_dir']}")

        spaced = self.root / "my plugin" / "herdr-review"
        spaced.parent.mkdir()
        spaced.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        res = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, FakeHerdr(), self.env, self.repo, spaced, which=which_ok, run_id="dlhs02",
        )
        self.assertEqual(res["hints"]["status"], f"'{spaced}' status --kind delegate")
        self.assertEqual(res["hints"]["close"], f"'{spaced}' close --kind delegate")
        self.assertEqual(res["hints"]["finish"], f"'{spaced}' run finish --run {res['run_dir']}")

    def test_delegate_semantic_tab_label_finish_and_close_roundtrip(self):
        plan = self.repo / "docs" / "superpowers" / "plans" / "2026-12-15-tab-names-plan.md"
        plan.write_text("# Tab names plan\n", encoding="utf-8")
        (self.repo / "dirty.txt").write_text("untracked\n", encoding="utf-8")

        res = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(plan)),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dltb01",
        )
        run_dir = Path(res["run_dir"])
        self.assertEqual(res["tab_title"], "tab-names")
        self.assertEqual(res["tab_label"], "dl: tab-names")
        self.assertEqual(self.herdr.calls_named("tab_create")[-1][3], "dl: tab-names")
        self.assertEqual(self.herdr.tab_labels[res["tab"]], "dl: tab-names")

        run_json = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        status_json = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(run_json["tab_title"], "tab-names")
        self.assertEqual(status_json["tab_title"], "tab-names")
        self.assertIn("?? dirty.txt", run_json["uncommitted"])
        agent_entry = status_json["agents"]["dltb01-codex"]
        self.assertEqual(agent_entry["tab_label"], "dl: tab-names")
        self.assertEqual(agent_entry["terminal_id"], "term_fake_2")

        wf = self.make_workflow(run_dir)
        wf.notify("herdr-review: нужен ответ", body="Уточните", sound="request")
        self.assertEqual(self.herdr.tab_labels[res["tab"]], "dl: tab-names ❓")
        wf.phase("delegated")
        self.assertEqual(self.herdr.tab_labels[res["tab"]], "dl: tab-names")

        (self.repo / "work.txt").write_text("done\n", encoding="utf-8")
        git(self.repo, "add", "work.txt")
        git(self.repo, "commit", "-q", "-m", "feat: tab names")
        wf.finish()
        self.assertEqual(self.herdr.tab_labels[res["tab"]], "dl: tab-names ✓")
        self.assertEqual(
            self.herdr.calls_named("notification_show")[-1],
            ("notification_show", "herdr-review: план выполнен", "tab-names (codex): готово, коммитов 1", "done"),
        )

        closed = wf.close(force=False, environ=self.env)
        self.assertEqual(closed["closed"], ["w1:t2"])
        self.assertEqual(closed["left_open"], [])
        self.assertEqual(closed["failed"], {})

        # Non-git workspace records uncommitted: None and accepts explicit --title
        plain_dir = self.root / "plain-work"
        plain_dir.mkdir()
        plain_plan = plain_dir / "plan.md"
        plain_plan.write_text("# Plain\n", encoding="utf-8")
        herdr_ng = FakeHerdr()
        res_ng = launch_delegate(
            DelegateOptions(profile="codex", mode="native", plan=str(plain_plan), title="auth retry"),
            self.cfg, herdr_ng, self.env, plain_dir, self.runner, which=which_ok, run_id="dltb02",
        )
        self.assertEqual(res_ng["tab_title"], "auth retry")
        self.assertEqual(res_ng["tab_label"], "dl: auth retry")
        ng_meta = json.loads((Path(res_ng["run_dir"]) / "run.json").read_text(encoding="utf-8"))
        self.assertIsNone(ng_meta["uncommitted"])

    def test_delegate_collision_disambiguates_and_notifies_with_disambiguated_title(self):
        plan1 = self.repo / "docs" / "superpowers" / "plans" / "2026-12-15-tab-names-plan.md"
        plan1.write_text("# Plan 1\n", encoding="utf-8")
        res1 = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(plan1)),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlco01",
        )
        self.assertEqual(res1["tab_title"], "tab-names")
        self.assertEqual(res1["tab_label"], "dl: tab-names")

        repo2 = self.root / "repo2"
        repo2.mkdir()
        git(repo2, "init", "-q", "-b", "master")
        git(repo2, "config", "user.email", "t@example.com")
        git(repo2, "config", "user.name", "T")
        (repo2 / "a.txt").write_text("one\n", encoding="utf-8")
        git(repo2, "add", "a.txt")
        git(repo2, "commit", "-q", "-m", "init")
        plan2 = repo2 / "2026-12-15-tab-names-plan.md"
        plan2.write_text("# Plan 2\n", encoding="utf-8")

        res2 = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(plan2)),
            self.cfg, self.herdr, self.env, repo2, self.runner, which=which_ok, run_id="dlco02",
        )
        self.assertEqual(res2["tab_title"], "tab-names/repo2")
        self.assertEqual(res2["tab_label"], "dl: tab-names/repo2")
        self.assertEqual(self.herdr.tab_labels[res2["tab"]], "dl: tab-names/repo2")

        wf2 = self.make_workflow(Path(res2["run_dir"]))
        wf2.finish()
        self.assertEqual(self.herdr.tab_labels[res2["tab"]], "dl: tab-names/repo2 ✓")
        self.assertEqual(
            self.herdr.calls_named("notification_show")[-1],
            ("notification_show", "herdr-review: план выполнен", "tab-names/repo2 (codex): готово, коммитов 0", "done"),
        )

    def test_finish_relabels_tab_after_herdr_restart_with_new_unowned_terminal_id(self):
        res = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlrs01",
        )
        # Simulate herdr restart: same tab ID, pane ID and label, but a brand-new terminal_id.
        self.herdr.pane_terminals[res["pane"]] = "term_after_restart"

        wf = self.make_workflow(Path(res["run_dir"]))
        wf.finish()
        self.assertEqual(self.herdr.tab_labels[res["tab"]], f"{res['tab_label']} ✓")

    def test_launch_delegate_forwards_clock_sleep_and_agy_poll_sec_for_agy_worker(self):
        herdr = FakeHerdr()
        seen: dict = {}
        orig_start = herdr.agent_start
        orig_prompt = herdr.agent_prompt

        def on_sleep(t: float) -> None:
            if t == 0.1 and "dir" in seen:
                (seen["dir"] / "dlpol1-agy-dl.state.json").write_text(
                    json.dumps({"agent_state": "idle", "context_window": 1000000, "seq": 1}),
                    encoding="utf-8",
                )

        clock = FakeClock(on_sleep=on_sleep)

        def start_hook(name, kind, pane, args, timeout_ms=300000):
            seen["dir"] = Path(args[args.index("--settings") + 1]).parent
            return orig_start(name, kind, pane, args, timeout_ms)

        def prompt_hook(name, text, until=None, timeout_ms=None):
            (seen["dir"] / f"{name}.state.json").write_text(
                json.dumps({"agent_state": "working", "context_window": 1000000, "seq": 2}),
                encoding="utf-8",
            )
            return orig_prompt(name, text, until=until, timeout_ms=timeout_ms)

        herdr.agent_start = start_hook
        herdr.agent_prompt = prompt_hook

        res = launch_delegate(
            DelegateOptions(profile="agy-dl", mode="subagent", plan=str(self.plan)),
            self.cfg, herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlpol1",
            clock=clock, sleep=clock.sleep, agy_poll_sec=0.05,
        )
        self.assertEqual(res["agent"], "dlpol1-agy-dl")
        self.assertEqual(res["phase"], "delegated")
        self.assertEqual(clock.sleeps, [0.05, 0.05])
        self.assertEqual(clock.t, 0.1)
        self.assertEqual(len(herdr.calls_named("agent_prompt")), 1)

    def test_cmd_delegate_wires_herdr_review_poll_sec_to_agy_poll_sec(self):
        fake_res = {
            "run_id": "dlpoll", "run_dir": "/r/dlpoll", "handoff_prompt": "/r/dlpoll/handoff.md",
            "workdir": "/w", "is_git": True, "branch": "feat", "head": "abc", "agent": "dlpoll-agy-dl",
            "profile": "agy-dl", "kind": "agy", "mode": "subagent",
            "skill": "superpowers:subagent-driven-development", "phase": "delegated",
            "tab": "w1:t2", "pane": "w1:p2", "tab_title": "demo", "tab_label": "dl: demo",
            "docs": {}, "warnings": [], "hints": {"focus": "f", "status": "s", "close": "c"},
        }
        args = build_parser().parse_args([
            "delegate", "--profile", "agy-dl", "--mode", "subagent", "--plan", str(self.plan), "--json",
        ])
        for env_extra, expected in (
            ({}, None),
            ({"HERDR_REVIEW_POLL_SEC": "0.01"}, 0.01),
            ({"HERDR_REVIEW_POLL_SEC": "5.0"}, agy.READY_POLL_SEC),
        ):
            with self.subTest(env=env_extra):
                with mock.patch("herdr_review.cli.load_config", return_value=self.cfg), \
                        mock.patch("herdr_review.cli.launch_delegate", return_value=fake_res) as mock_dl, \
                        redirect_stdout(io.StringIO()):
                    rc = cmd_delegate(args, {**self.env, **env_extra})
                self.assertEqual(rc, 0)
                self.assertEqual(mock_dl.call_args.kwargs["agy_poll_sec"], expected)

    def test_delegate_workflow_label_never_adds_hourglass_on_run_prompt(self):
        res = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dllb01",
        )
        run_dir = Path(res["run_dir"])
        agent = res["agent"]
        tab = res["tab"]
        wf = self.make_workflow(run_dir)

        self.assertEqual(wf._label(agent, "starting"), "dl: demo")
        self.assertEqual(wf._label(agent, "working"), "dl: demo")
        self.assertEqual(wf._label(agent, "prompt_stalled"), "dl: demo")
        self.assertEqual(wf._label(agent, "done"), "dl: demo ✓")
        self.assertEqual(wf._label(agent, "failed"), "dl: demo ✗")
        self.assertEqual(wf._label(agent, "blocked"), "dl: demo ❓")

        out_ok = wf.prompt(agent)
        self.assertEqual(out_ok["state"], "working")
        self.assertEqual(self.herdr.tab_labels[tab], "dl: demo")
        self.assertNotIn("⏳", self.herdr.tab_labels[tab])

        self.herdr.prompt_errors[agent] = ("agent_prompt_stalled", "no activity")
        out_stalled = wf.prompt(agent)
        self.assertEqual(out_stalled["state"], "prompt_stalled")
        self.assertEqual(self.herdr.tab_labels[tab], "dl: demo")
        self.assertNotIn("⏳", self.herdr.tab_labels[tab])

    def test_delegate_workflow_prompt_revives_aborted_run_to_delegated(self):
        herdr = FakeHerdr()
        orig_prompt = herdr.agent_prompt

        def always_stall(name, text, until=None, timeout_ms=None):
            herdr.calls.append(("agent_prompt", name, text, until, timeout_ms))
            return HerdrResult(False, 1, error_code="agent_prompt_stalled", message="stalled")

        herdr.agent_prompt = always_stall
        with self.assertRaises(DelegateError):
            launch_delegate(
                DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
                self.cfg, herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlrv01",
            )
        herdr.agent_prompt = orig_prompt
        project_dir = self.runs_dir / project_slug(self.repo)
        run_dir = [d for d in project_dir.iterdir() if not d.is_symlink() and d.name.endswith("-dlrv01")][0]
        before = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(before["phase"], "aborted")
        self.assertIsNotNone(before["abort_reason"])

        wf_clock = FakeClock()
        wf = DelegateWorkflow(run_dir, herdr=herdr, poll_sec=0, clock=wf_clock, sleep=wf_clock.sleep)
        # If prompt stalls again, phase remains aborted.
        herdr.prompt_errors["dlrv01-codex"] = ("agent_prompt_stalled", "still stalled")
        stalled = wf.prompt("dlrv01-codex")
        self.assertEqual(stalled["state"], "prompt_stalled")
        mid = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(mid["phase"], "aborted")
        self.assertIsNotNone(mid["abort_reason"])

        # Once prompt succeeds into working, phase transitions aborted -> delegated with abort_reason=None.
        out = wf.prompt("dlrv01-codex")
        self.assertEqual(out["state"], "working")
        after = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(after["phase"], "delegated")
        self.assertIsNone(after["abort_reason"])
        self.assertEqual(herdr.tab_labels["w1:t2"], "dl: demo")

    def test_delegate_workflow_prompt_revival_updates_latest_handles_agy_confirm_failed_and_refuses_finished(self):
        project_dir = self.runs_dir / project_slug(self.repo)
        latest_link = project_dir / "latest-delegate"

        # 1) Earlier delegate holds latest-delegate; reviving a newer aborted delegate updates latest-delegate.
        earlier = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, self.herdr, self.env, self.repo, self.runner, which=which_ok, run_id="dlrv10",
        )
        earlier_dir = Path(earlier["run_dir"])
        self.assertEqual(os.readlink(latest_link), earlier_dir.name)

        herdr_ab = FakeHerdr()
        orig_ab_prompt = herdr_ab.agent_prompt

        def always_stall(name, text, until=None, timeout_ms=None):
            herdr_ab.calls.append(("agent_prompt", name, text, until, timeout_ms))
            return HerdrResult(False, 1, error_code="agent_prompt_stalled", message="stalled")

        herdr_ab.agent_prompt = always_stall
        with self.assertRaises(DelegateError):
            launch_delegate(
                DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
                self.cfg, herdr_ab, self.env, self.repo, self.runner, which=which_ok, run_id="dlrv11",
            )
        herdr_ab.agent_prompt = orig_ab_prompt
        aborted_dir = [d for d in project_dir.iterdir() if not d.is_symlink() and d.name.endswith("-dlrv11")][0]
        # Aborted launch did not replace latest-delegate.
        self.assertEqual(os.readlink(latest_link), earlier_dir.name)

        wf_ab = DelegateWorkflow(aborted_dir, herdr=herdr_ab, poll_sec=0, sleep=lambda _: None)
        out_ab = wf_ab.prompt("dlrv11-codex")
        self.assertEqual(out_ab["state"], "working")
        self.assertEqual(json.loads((aborted_dir / "status.json").read_text(encoding="utf-8"))["phase"], "delegated")
        self.assertEqual(os.readlink(latest_link), aborted_dir.name)

        # 2) Reviving an aborted agy delegate whose prompt immediately enters blocked (AGY_CONFIRM_REASON, not held, prompted=True)
        # transitions aborted -> delegated, updates latest-delegate, and close(force=False) refuses to close it.
        herdr_agy = FakeHerdr()
        herdr_agy.screens["dlrv12-agy-dl"] = "Antigravity CLI 1.6.0\nuser@example.com · Pro\n/repo\n>\n"
        orig_agy_start = herdr_agy.agent_start
        orig_agy_prompt = herdr_agy.agent_prompt

        def start_writes_idle(name, kind, pane, args, timeout_ms=300000):
            res = orig_agy_start(name, kind, pane, args, timeout_ms)
            cand = [d for d in project_dir.iterdir() if not d.is_symlink() and d.name.endswith("-dlrv12")]
            if cand:
                sp = agy.state_path(cand[0], name)
                sp.parent.mkdir(parents=True, exist_ok=True)
                sp.write_text(json.dumps({"agent_state": "idle", "context_window": 1000000, "seq": 1}), encoding="utf-8")
            return res

        herdr_agy.agent_start = start_writes_idle
        herdr_agy.agent_prompt = lambda name, text, until=None, timeout_ms=None: (
            herdr_agy.calls.append(("agent_prompt", name, text, until, timeout_ms))
            or HerdrResult(False, 1, error_code="agent_prompt_stalled", message="stalled")
        )
        agy_clock = FakeClock()
        with self.assertRaises(DelegateError):
            launch_delegate(
                DelegateOptions(profile="agy-dl", mode="subagent", plan=str(self.plan)),
                self.cfg, herdr_agy, self.env, self.repo, self.runner, which=which_ok, run_id="dlrv12",
                clock=agy_clock, sleep=agy_clock.sleep,
            )
        agy_dir = [d for d in project_dir.iterdir() if not d.is_symlink() and d.name.endswith("-dlrv12")][0]
        self.assertEqual(json.loads((agy_dir / "status.json").read_text(encoding="utf-8"))["phase"], "aborted")
        self.assertEqual(os.readlink(latest_link), aborted_dir.name)

        def prompt_opens_confirm(name, text, until=None, timeout_ms=None):
            sp = agy.state_path(agy_dir, name)
            sp.write_text(
                json.dumps({"agent_state": "tool_use", "confirm": True, "context_window": 1000000, "seq": 2}),
                encoding="utf-8",
            )
            return orig_agy_prompt(name, text, until=until, timeout_ms=timeout_ms)

        herdr_agy.agent_prompt = prompt_opens_confirm
        wf_agy_clock = FakeClock()
        wf_agy = DelegateWorkflow(agy_dir, herdr=herdr_agy, poll_sec=0, clock=wf_agy_clock, sleep=wf_agy_clock.sleep)
        out_agy = wf_agy.prompt("dlrv12-agy-dl")
        self.assertEqual((out_agy["state"], out_agy["reason"]), ("blocked", "agy waits for a confirmation"))
        self.assertNotIn("held", out_agy)
        agy_disk = json.loads((agy_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(agy_disk["phase"], "delegated")
        self.assertIsNone(agy_disk["abort_reason"])
        self.assertTrue(agy_disk["agents"]["dlrv12-agy-dl"]["prompted"])
        self.assertEqual(os.readlink(latest_link), agy_dir.name)
        with self.assertRaises(RunnerError) as close_ctx:
            wf_agy.close(force=False, environ=self.env)
        self.assertIn("phase delegated", str(close_ctx.exception))

        # 3) Reviving a failed delegate transitions failed -> delegated, clears finished_at & abort_reason,
        # updates latest-delegate, and allows subsequent finish().
        herdr_fail = FakeHerdr()
        res_fail = launch_delegate(
            DelegateOptions(profile="codex", mode="subagent", plan=str(self.plan)),
            self.cfg, herdr_fail, self.env, self.repo, self.runner, which=which_ok, run_id="dlrv13",
        )
        fail_dir = Path(res_fail["run_dir"])
        wf_fail = DelegateWorkflow(fail_dir, herdr=herdr_fail, poll_sec=0, sleep=lambda _: None)
        wf_fail.fail("dlrv13-codex", "missing tool")
        # Point latest-delegate back to earlier_dir and seed an abort_reason to confirm both get updated/cleared.
        latest_link.unlink()
        latest_link.symlink_to(earlier_dir.name)
        st_fail = RunStatus.load(fail_dir)
        st_fail.set("abort_reason", "stale abort")
        st_fail.save()
        self.assertIsNotNone(json.loads((fail_dir / "status.json").read_text(encoding="utf-8"))["finished_at"])

        out_fail_rev = wf_fail.prompt("dlrv13-codex")
        self.assertEqual(out_fail_rev["state"], "working")
        rev_disk = json.loads((fail_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(rev_disk["phase"], "delegated")
        self.assertIsNone(rev_disk["finished_at"])
        self.assertIsNone(rev_disk["abort_reason"])
        self.assertFalse(rev_disk["waiting_for_user"])
        self.assertEqual(os.readlink(latest_link), fail_dir.name)

        fin = wf_fail.finish()
        self.assertEqual(fin["phase"], "finished")

        # 4) Calling prompt() on a finished delegate raises RunnerError without calling herdr.agent_prompt.
        prompts_before = len(herdr_fail.calls_named("agent_prompt"))
        with self.assertRaises(RunnerError) as fin_ctx:
            wf_fail.prompt("dlrv13-codex")
        self.assertIn("already finished", str(fin_ctx.exception))
        self.assertEqual(len(herdr_fail.calls_named("agent_prompt")), prompts_before)


if __name__ == "__main__":
    unittest.main()
