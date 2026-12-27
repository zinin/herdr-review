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

from herdr_review import agy
from herdr_review.cli import build_parser, cmd_launch
from herdr_review.config import parse_config
from herdr_review.dialogs import ADD_DIR_REFUSAL, AGY_LOGIN_REFUSAL, MCP_REFUSAL, MCP_UNCHECKED
from herdr_review.kinds import opencode_config
from herdr_review.herdr import Herdr
from herdr_review.launch import LaunchError, LaunchOptions, _unfinished_runs, launch, new_run_id, project_slug, resolve_selection
from tests.unit.fakeherdr import FakeHerdr
from tests.unit.test_agy import FakeClock
from tests.unit.test_dialogs import AGY_LOGIN_METHOD, CLAUDE_ADD_DIR, CLAUDE_IDLE, MCP_MANY, MCP_ONE
from tests.unit.test_gitutil import write_bytes_name

RAW = {
    "profiles": {
        "claude-opus": {"kind": "claude", "args": ["--model", "opus"], "env": {"ANTHROPIC_AUTH_TOKEN": "s3cret"}},
        "codex": {"kind": "codex", "args": ["-m", "gpt-5.5"]},
        "ghost": {"kind": "nosuchbinary"},
    },
    "presets": {"default": {"reviewers": ["claude-opus", "codex"], "orchestrator": "claude-opus", "fixer": "codex"}},
    "settings": {"checkin_sec": 7},
}
ENV = {"HERDR_ENV": "1", "HERDR_WORKSPACE_ID": "w1"}
MIMO_CONFIG = '{"model": "xiaomi-token-plan-sgp/mimo-v2.6-pro"}'


def session_settings(runs_dir) -> str:
    """The --settings value of a claude agent whose runs directory is <runs_dir>."""
    return ('{"enableAllProjectMcpServers": true, "attribution": {"commit": ""}, '
            '"permissions": {"additionalDirectories": ["' + str(runs_dir) + '"]}}')


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def make_repo(d: Path) -> Path:
    repo = d / "My Project"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "master")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "T")
    (repo / "a.txt").write_text("one\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "switch", "-q", "-c", "feat/x")
    (repo / "a.txt").write_text("two\n")
    git(repo, "commit", "-q", "-am", "change")
    return repo


def which_ok(kind):
    return None if kind == "nosuchbinary" else f"/usr/bin/{kind}"


class LaunchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = make_repo(self.root)
        self.cfg = parse_config(RAW, {})
        self.cfg.settings.runs_dir = self.root / "runs"
        self.herdr = FakeHerdr()
        self.runner = self.root / "bin" / "herdr-review"
        self.runner.parent.mkdir()
        self.runner.write_text("#!/bin/sh\nexit 0\n")

    def tearDown(self):
        self.tmp.cleanup()

    def do_launch(self, **kw):
        opts = LaunchOptions(**kw)
        return launch(opts, self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok, run_id="hrtest")

    def use_opencode(self, reviewers=("mimo", "codex"), orchestrator="claude-opus", fixer="claude-opus", args=(), env=None, profiles=None, environ=None):
        """self.cfg with an opencode profile `mimo` next to the usual ones and <profiles>, parsed in <environ>."""
        mimo = {"kind": "opencode", "args": list(args), "env": {"OPENCODE_CONFIG_CONTENT": MIMO_CONFIG, **(env or {})}}
        raw = {
            "profiles": {**RAW["profiles"], "mimo": mimo, **(profiles or {})},
            "presets": {"default": {"reviewers": list(reviewers), "orchestrator": orchestrator, "fixer": fixer}},
            "settings": {"checkin_sec": 7},
        }
        self.cfg = parse_config(raw, environ or {})
        self.cfg.settings.runs_dir = self.root / "runs"

    def test_happy_path_creates_run_and_starts_orchestrator(self):
        res = self.do_launch(description="Added the thing", plan="docs/plan.md")
        run_dir = Path(res["run_dir"])
        self.assertEqual(res["run_id"], "hrtest")
        self.assertEqual(res["orchestrator"], "hrtest-orch")
        self.assertEqual(res["reviewers"], ["claude-opus", "codex"])
        self.assertEqual(res["tab"], "w1:t2")
        self.assertTrue(run_dir.name.endswith("-hrtest"))
        self.assertRegex(run_dir.parent.name, r"^my-project-[0-9a-f]{6}$")
        self.assertEqual((run_dir.parent / "latest").resolve(), run_dir.resolve())
        run_json = json.loads((run_dir / "run.json").read_text())
        self.assertEqual(run_json["branch"], "feat/x")
        self.assertEqual(run_json["base"], "master")
        self.assertEqual(run_json["checkin_sec"], 7)
        self.assertEqual(run_json["workspace_id"], "w1")
        self.assertEqual(run_json["reviewers"][0]["name"], "hrtest-claude-opus")
        self.assertEqual(run_json["reviewers"][0]["env_keys"], ["ANTHROPIC_AUTH_TOKEN"])
        self.assertEqual(run_json["fixer"]["name"], "hrtest-fixer")
        self.assertEqual(run_json["runner"], str(self.runner))
        prompt = (run_dir / "prompts" / "codex.md").read_text()
        self.assertIn(str(run_dir / "reviews" / "codex.md"), prompt)
        self.assertIn("Added the thing", prompt)
        self.assertIn(run_json["merge_base"], prompt)
        orch = (run_dir / "orchestrator.md").read_text()
        self.assertIn(f"{self.runner} run wait", orch)
        self.assertNotIn(f'"{self.runner}"', orch)
        self.assertIn("hrtest-codex", orch)
        self.assertIn("autodecide: false", orch)
        self.assertIn("Scope: commits — the change is `git diff", orch)
        self.assertIn(f"HEAD at launch `{run_json['head']}`", orch)
        self.assertIn(f"scratch `{run_dir}/scratch/codex/`", orch)
        self.assertIn("(0 entries;", orch)
        for f in ("run.json", "orchestrator.md", "runner.log"):
            self.assertNotIn("s3cret", (run_dir / f).read_text())
        status = json.loads((run_dir / "status.json").read_text())
        self.assertEqual(status["phase"], "reviewing")
        self.assertEqual(status["orchestrator"]["pane"], "w1:p2")
        tab_call = self.herdr.calls_named("tab_create")[0]
        self.assertEqual(tab_call[3], "rv x: orch")
        self.assertEqual(tab_call[4]["HERDR_REVIEW_RUN"], str(run_dir))
        self.assertEqual(tab_call[4]["ANTHROPIC_AUTH_TOKEN"], "s3cret")
        self.assertEqual(self.herdr.calls_named("agent_start")[0], ("agent_start", "hrtest-orch", "claude", "w1:p2", ["--settings", session_settings((self.root / "runs").resolve()), "--model", "opus"]))
        prompt_call = self.herdr.calls_named("agent_prompt")[0]
        self.assertEqual(prompt_call[2], f"Read {run_dir / 'orchestrator.md'} and follow it exactly. Do not stop until the run is finished.")
        self.assertEqual(prompt_call[3:], ("working", 60000))
        self.assertEqual(self.herdr.calls_named("tab_focus"), [])
        self.assertEqual(res["hints"]["focus"], "herdr agent focus hrtest-orch")
        self.assertEqual(stat.S_IMODE(run_dir.stat().st_mode), 0o700)

    def test_the_herdr_session_of_the_launch_is_recorded(self):
        socket = "/home/u/.config/herdr/sessions/ai/herdr.sock"
        environ = {**ENV, "HERDR_SESSION": "ai", "HERDR_SOCKET_PATH": socket}
        res = launch(LaunchOptions(), self.cfg, self.herdr, environ, self.repo, self.runner, which=which_ok, run_id="hrtest")
        run_json = json.loads((Path(res["run_dir"]) / "run.json").read_text())
        self.assertEqual((run_json["herdr_session"], run_json["herdr_socket_path"]), ("ai", socket))
        res = launch(LaunchOptions(), self.cfg, FakeHerdr(), ENV, self.repo, self.runner, which=which_ok, run_id="hrbare")
        run_json = json.loads((Path(res["run_dir"]) / "run.json").read_text())
        self.assertEqual((run_json["herdr_session"], run_json["herdr_socket_path"]), (None, None))

    def test_masks_raw_env_var_values_not_only_expanded_profile_env(self):
        raw = {
            "profiles": {
                "claude-opus": {
                    "kind": "claude",
                    "args": ["--model", "opus"],
                    "env": {"ANTHROPIC_AUTH_TOKEN": "Bearer ${ZAI_TOKEN}"},
                },
                "codex": {"kind": "codex", "args": ["-m", "gpt-5.5"]},
            },
            "presets": {"default": {"reviewers": ["claude-opus", "codex"], "orchestrator": "claude-opus", "fixer": "codex"}},
        }
        cfg = parse_config(raw, {"ZAI_TOKEN": "raw-token-xyz"})
        cfg.settings.runs_dir = self.root / "runs"
        env = {**ENV, "ZAI_TOKEN": "raw-token-xyz"}
        launch(LaunchOptions(description="d"), cfg, self.herdr, env, self.repo, self.runner, which=which_ok, run_id="hrtest")
        self.assertIn("raw-token-xyz", self.herdr.mask_values)
        self.assertIn("Bearer raw-token-xyz", self.herdr.mask_values)

    def test_a_short_plain_env_value_stays_readable_in_the_log(self):
        env = {"ANTHROPIC_AUTH_TOKEN": "sk-tiny", "ANTHROPIC_MODEL": "opus", "ANTHROPIC_BASE_URL": "https://api.z.ai/api/anthropic"}
        raw = {
            "profiles": {
                "claude-opus": {"kind": "claude", "args": ["--model", "opus"], "env": env},
                "codex": {"kind": "codex", "args": ["-m", "gpt-5.5"]},
            },
            "presets": {"default": {"reviewers": ["claude-opus", "codex"], "orchestrator": "claude-opus", "fixer": "codex"}},
        }
        cfg = parse_config(raw, {})
        cfg.settings.runs_dir = self.root / "runs"
        launch(LaunchOptions(), cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok, run_id="hrtest")
        self.assertIn("sk-tiny", self.herdr.mask_values)                      # short, but the name says token
        self.assertIn("https://api.z.ai/api/anthropic", self.herdr.mask_values)   # plain name, but long
        self.assertNotIn("opus", self.herdr.mask_values)                      # short and plain: left alone
        # What that list does to the line the client writes into runner.log:
        lines = []
        Herdr(binary="herdr-fake", log=lines.append, mask_values=self.herdr.mask_values).tab_create(
            "w1", str(self.repo), "rv-hrtest: claude-opus", env)
        self.assertIn("ANTHROPIC_MODEL=opus", lines[0])
        self.assertIn("ANTHROPIC_AUTH_TOKEN=***", lines[0])
        self.assertNotIn("sk-tiny", lines[0])

    def test_a_dirty_tree_stays_outside_a_review_of_the_commits(self):
        (self.repo / "a.txt").write_text("dirty\n")
        (self.repo / "notes").mkdir()
        (self.repo / "notes" / "todo.md").write_text("mine\n")
        res = self.do_launch()
        run_dir = Path(res["run_dir"])
        self.assertEqual(res["scope"], "commits")
        self.assertEqual(res["uncommitted"], [" M a.txt", "?? notes/"])
        self.assertIsNone(res["untracked"])
        self.assertFalse(any("uncommitted" in w for w in res["warnings"]))
        self.assertEqual((run_dir / "uncommitted.txt").read_text(), " M a.txt\n?? notes/\n")
        self.assertFalse((run_dir / "untracked.txt").exists())
        run_json = json.loads((run_dir / "run.json").read_text())
        self.assertEqual((run_json["scope"], run_json["uncommitted"]), ("commits", [" M a.txt", "?? notes/"]))
        head = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(run_json["head"], head)
        prompt = (run_dir / "prompts" / "codex.md").read_text()
        self.assertIn(f"git diff {run_json['merge_base']} HEAD --", prompt)
        self.assertIn("?? notes/", prompt)
        self.assertNotIn("git ls-files --others", prompt)

    def test_nothing_committed_reviews_the_working_tree(self):
        git(self.repo, "switch", "-q", "master")
        git(self.repo, "switch", "-q", "-c", "wip")
        (self.repo / "new.py").write_text("print(1)\n")
        (self.repo / "blob.bin").write_bytes(b"\0\1\2")
        res = self.do_launch()
        self.assertEqual(res["scope"], "worktree")
        self.assertEqual(res["untracked"], {"files": 2, "skipped": 1})
        prompt = (Path(res["run_dir"]) / "prompts" / "codex.md").read_text()
        self.assertIn("- `new.py` (9 B)", prompt)
        self.assertIn("- `blob.bin` (3 B) — skip: binary", prompt)

    def test_the_worktree_scope_lists_every_untracked_file_with_its_marks_on_disk(self):
        git(self.repo, "switch", "-q", "master")
        git(self.repo, "switch", "-q", "-c", "wip")
        for i in range(105):
            (self.repo / f"new{i:03}.py").write_text("print(1)\n")
        (self.repo / "zz.bin").write_bytes(b"\0\1\2")               # sorted last: past the inline cap
        res = self.do_launch()
        run_dir = Path(res["run_dir"])
        listing = (run_dir / "untracked.txt").read_text()
        self.assertEqual(len(listing.splitlines()), 106)
        self.assertTrue(listing.startswith("- `new000.py` (9 B)\n"))
        self.assertTrue(listing.endswith("- `zz.bin` (3 B) — skip: binary\n"))
        prompt = (run_dir / "prompts" / "codex.md").read_text()
        self.assertNotIn("zz.bin", prompt)
        self.assertIn(f"…and 6 more: `{run_dir / 'untracked.txt'}` lists them all with the same marks.", prompt)

    def test_the_worktree_scope_lists_a_name_that_is_not_utf8_quoted(self):
        git(self.repo, "switch", "-q", "master")
        git(self.repo, "switch", "-q", "-c", "wip")
        write_bytes_name(self, self.repo, b"caf\xe9.py", b"print(1)\n")   # APFS refuses it
        res = self.do_launch()
        self.assertEqual(res["untracked"], {"files": 1, "skipped": 0})
        run_dir = Path(res["run_dir"])
        self.assertEqual((run_dir / "untracked.txt").read_text(), '- `"caf\\351.py"` (9 B)\n')
        self.assertIn('- `"caf\\351.py"` (9 B)', (run_dir / "prompts" / "codex.md").read_text())

    def test_the_worktree_scope_lists_a_name_that_holds_a_cr_quoted(self):
        git(self.repo, "switch", "-q", "master")
        git(self.repo, "switch", "-q", "-c", "wip")
        (self.repo / "Icon\r").write_bytes(b"")                             # macOS's folder-icon file
        res = self.do_launch()
        self.assertEqual(res["untracked"], {"files": 1, "skipped": 0})
        run_dir = Path(res["run_dir"])
        self.assertEqual((run_dir / "untracked.txt").read_text(), '- `"Icon\\r"` (0 B)\n')
        self.assertIn('- `"Icon\\r"` (0 B)', (run_dir / "prompts" / "codex.md").read_text())

    def test_the_scope_flag_overrides_the_setting(self):
        (self.repo / "new.py").write_text("x\n")
        self.cfg.settings.scope = "worktree"
        self.assertEqual(self.do_launch()["scope"], "worktree")
        res = launch(LaunchOptions(scope="commits"), self.cfg, FakeHerdr(), ENV, self.repo, self.runner, which=which_ok, run_id="hrcommits")
        self.assertEqual(res["scope"], "commits")

    def test_the_fixer_skeletons_carry_the_commit_rule_of_the_scope(self):
        (self.repo / "new.py").write_text("x\n")
        worktree = launch(LaunchOptions(scope="worktree"), self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok, run_id="hrwork")
        orch = (Path(worktree["run_dir"]) / "orchestrator.md").read_text()
        self.assertEqual(orch.count("Commit nothing. The change under review is uncommitted work"), 2)   # both skeletons
        self.assertNotIn("git commit --only", orch)
        commits = launch(LaunchOptions(scope="commits"), self.cfg, FakeHerdr(), ENV, self.repo, self.runner, which=which_ok, run_id="hrcommits")
        orch = (Path(commits["run_dir"]) / "orchestrator.md").read_text()
        self.assertNotIn("Commit nothing.", orch)
        self.assertEqual(orch.count("git commit --only -F"), 2)

    def test_the_reviewers_and_the_fixer_run_heavy_commands_through_this_runner(self):
        res = self.do_launch()
        run_dir = Path(res["run_dir"])
        wrapped = f"{self.runner} exclusive -- <command> [args…]"
        self.assertIn(wrapped, (run_dir / "prompts" / "codex.md").read_text())
        self.assertEqual((run_dir / "orchestrator.md").read_text().count(wrapped), 2)    # both fixer skeletons

    def test_commits_scope_without_commits_is_refused(self):
        git(self.repo, "switch", "-q", "master")
        git(self.repo, "switch", "-q", "-c", "wip")
        (self.repo / "new.py").write_text("x\n")
        with self.assertRaises(LaunchError) as ctx:
            self.do_launch(scope="commits")
        self.assertIn("nothing committed on this branch since master", str(ctx.exception))
        self.assertFalse((self.root / "runs").exists())          # refused before any run directory

    def test_every_reviewer_gets_a_scratch_directory(self):
        res = self.do_launch()
        run_dir = Path(res["run_dir"])
        self.assertEqual(sorted(p.name for p in (run_dir / "scratch").iterdir()), ["claude-opus", "codex"])
        self.assertIn(str(run_dir / "scratch" / "codex"), (run_dir / "prompts" / "codex.md").read_text())

    def test_a_long_list_of_uncommitted_files_is_capped_in_the_prompt_and_complete_on_disk(self):
        for i in range(60):
            (self.repo / f"junk{i:02}.txt").write_text("x\n")
        res = self.do_launch()
        run_dir = Path(res["run_dir"])
        self.assertEqual(len((run_dir / "uncommitted.txt").read_text().splitlines()), 60)
        prompt = (run_dir / "prompts" / "codex.md").read_text()
        self.assertIn("?? junk49.txt", prompt)
        self.assertNotIn("?? junk50.txt", prompt)
        self.assertIn(f"…and 10 more: {run_dir / 'uncommitted.txt'} lists them all.", prompt)

    def test_focus_switches_to_the_tab(self):
        self.do_launch(focus=True)
        self.assertEqual(self.herdr.calls_named("tab_focus"), [("tab_focus", "w1:t2")])

    def test_missing_reviewer_binary_is_skipped_with_warning(self):
        res = self.do_launch(reviewers=["claude-opus", "ghost"])
        self.assertEqual(res["reviewers"], ["claude-opus"])
        self.assertEqual(res["skipped"], ["ghost"])
        self.assertTrue(any("ghost" in w for w in res["warnings"]))
        with self.assertRaises(LaunchError):
            self.do_launch(reviewers=["ghost"])
        with self.assertRaises(LaunchError):
            self.do_launch(orchestrator="ghost")

    def test_preflight_failures(self):
        with self.assertRaises(LaunchError):
            launch(LaunchOptions(), self.cfg, self.herdr, {}, self.repo, self.runner, which=which_ok)
        self.herdr.server_running = False
        with self.assertRaises(LaunchError):
            self.do_launch()
        self.herdr.server_running = True
        with self.assertRaises(LaunchError):
            launch(LaunchOptions(), self.cfg, self.herdr, ENV, self.root, self.runner, which=which_ok)
        with self.assertRaises(LaunchError):
            self.do_launch(preset="nope")
        with self.assertRaises(LaunchError):
            self.do_launch(base="no-such-branch")
        git(self.repo, "switch", "-q", "master")
        with self.assertRaises(LaunchError) as ctx:
            self.do_launch()
        self.assertIn("nothing to review", str(ctx.exception))

    def test_selection_resolution(self):
        self.assertEqual(resolve_selection(self.cfg, LaunchOptions()), (["claude-opus", "codex"], "claude-opus", "codex"))
        self.assertEqual(resolve_selection(self.cfg, LaunchOptions(reviewers=["codex"], fixer="claude-opus")), (["codex"], "claude-opus", "claude-opus"))
        with self.assertRaises(LaunchError):
            resolve_selection(self.cfg, LaunchOptions(reviewers=["codex", "codex"]))
        with self.assertRaises(LaunchError):
            resolve_selection(self.cfg, LaunchOptions(reviewers=["zzz"]))
        self.cfg.presets.clear()
        with self.assertRaises(LaunchError):
            resolve_selection(self.cfg, LaunchOptions())
        self.assertEqual(resolve_selection(self.cfg, LaunchOptions(reviewers=["codex"], orchestrator="codex", fixer="codex")), (["codex"], "codex", "codex"))

    def test_layout_and_autodecide_overrides(self):
        res = self.do_launch(layout="grid", autodecide=True)
        self.assertEqual(res["layout"], "grid")
        self.assertTrue(res["autodecide"])
        self.assertIn("autodecide: true", (Path(res["run_dir"]) / "orchestrator.md").read_text())

    def test_stalled_prompt_is_retried_once_then_fails(self):
        self.herdr.prompt_errors["hrtest-orch"] = ("agent_prompt_stalled", "no activity")
        res = self.do_launch()
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 2)
        self.assertEqual(res["run_id"], "hrtest")
        herdr2 = FakeHerdr()
        herdr2.prompt_errors["hrtest2-orch"] = ("agent_prompt_stalled", "no activity")
        original = herdr2.agent_prompt

        def always_stalled(name, text, until=None, timeout_ms=None):
            herdr2.prompt_errors[name] = ("agent_prompt_stalled", "no activity")
            return original(name, text, until, timeout_ms)

        herdr2.agent_prompt = always_stalled
        with self.assertRaises(LaunchError) as ctx:
            launch(LaunchOptions(), self.cfg, herdr2, ENV, self.repo, self.runner, which=which_ok, run_id="hrtest2")
        self.assertIn("herdr agent prompt hrtest2-orch", str(ctx.exception))

    def test_orchestrator_start_failure_mentions_tab_and_screen(self):
        self.herdr.start_errors["hrtest-orch"] = ("agent_start_failed", "kind not installed")
        self.herdr.pane_screens["w1:p2"] = "bash: claude: command not found\n"
        with self.assertRaises(LaunchError) as ctx:
            self.do_launch()
        self.assertIn("w1:t2", str(ctx.exception))
        self.assertIn("command not found", str(ctx.exception))

    def test_failure_after_the_run_directory_exists_marks_the_run_aborted(self):
        self.herdr.start_errors["hrtest-orch"] = ("agent_start_failed", "kind not installed")
        self.herdr.pane_screens["w1:p2"] = "bash: claude: command not found\n"
        with self.assertRaises(LaunchError) as ctx:
            self.do_launch()
        message = str(ctx.exception)
        self.assertIn("Tab w1:t2 is left open for inspection", message)   # the message is untouched
        self.assertIn("Run directory:", message)
        run_dir = next((self.root / "runs").glob("*/*-hrtest"))
        status = json.loads((run_dir / "status.json").read_text())
        self.assertEqual(status["phase"], "aborted")
        self.assertEqual(status["abort_reason"], message)

    def test_a_failed_write_into_the_run_directory_is_a_launch_error(self):
        real = Path.write_text

        def no_space_for_run_json(path, *args, **kwargs):
            if path.name == "run.json":
                raise OSError(28, "No space left on device")
            return real(path, *args, **kwargs)

        with mock.patch.object(Path, "write_text", no_space_for_run_json):
            with self.assertRaises(LaunchError) as ctx:
                self.do_launch()
        run_dir = next((self.root / "runs").glob("*/*-hrtest"))
        self.assertIn(f"cannot write the run directory {run_dir}", str(ctx.exception))
        self.assertIn("No space left on device", str(ctx.exception))

    def test_unfinished_runs_skips_both_terminal_phases(self):
        project = self.root / "runs" / "some-project"
        for name, phase in (("a", "finished"), ("b", "aborted"), ("c", "starting"), ("d", "reviewing"), ("e", "disputed")):
            d = project / name
            d.mkdir(parents=True)
            (d / "status.json").write_text(json.dumps({"agents": {}, "phase": phase}))
        self.assertEqual(_unfinished_runs(project), ["c (starting)", "d (reviewing)", "e (disputed)"])

    def test_trust_dialog_is_resolved_automatically(self):
        self.herdr.start_errors["hrtest-orch"] = ("agent_not_ready", "blocked during startup")
        self.herdr.screens["hrtest-orch"] = "❯ No, exit\n  Yes, I trust this folder\n"
        res = self.do_launch()
        self.assertEqual(res["orchestrator"], "hrtest-orch")
        self.assertIn(("agent_send_keys", "hrtest-orch", ("down", "enter")), self.herdr.calls)
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)

    def test_tab_create_failure_leaves_latest_untouched_and_names_run_dir(self):
        first = self.do_launch()
        latest = Path(first["run_dir"]).parent / "latest"
        before = latest.resolve()
        herdr2 = FakeHerdr()

        def failing_tab_create(*a, **kw):
            from herdr_review.herdr import HerdrResult
            return HerdrResult(False, 1, error_code="herdr_failed", message="no space")

        herdr2.tab_create = failing_tab_create
        with self.assertRaises(LaunchError) as ctx:
            launch(LaunchOptions(), self.cfg, herdr2, ENV, self.repo, self.runner, which=which_ok, run_id="hrsecond")
        self.assertEqual(latest.resolve(), before)
        self.assertIn("hrsecond", str(ctx.exception))
        self.assertIn("Run directory:", str(ctx.exception))

    def test_unfinished_run_warning(self):
        first = self.do_launch()
        herdr2 = FakeHerdr()
        res = launch(LaunchOptions(), self.cfg, herdr2, ENV, self.repo, self.runner, which=which_ok, run_id="hrsecond")
        self.assertTrue(any("not finished" in w and "hrtest" in w for w in res["warnings"]))
        self.assertNotEqual(res["run_dir"], first["run_dir"])

    def test_run_id_and_slug(self):
        rid = new_run_id()
        self.assertRegex(rid, r"^hr[a-z0-9]{4}$")
        self.assertRegex(project_slug(Path("/x/My Project.Name")), r"^my-project-name-[0-9a-f]{6}$")
        self.assertEqual(project_slug(Path("/x/app")), project_slug(Path("/x/app")))        # stable per path
        self.assertNotEqual(project_slug(Path("/one/app")), project_slug(Path("/two/app")))  # unique per path

    def test_orch_tab_gets_config_path_and_only_the_selected_profiles_env_vars(self):
        raw = {
            "profiles": {
                "claude-opus": {"kind": "claude", "args": ["--model", "opus"], "env": {"ANTHROPIC_AUTH_TOKEN": "s3cret"}},
                "codex": {"kind": "codex", "args": ["-m", "gpt-5.5"], "env": {"OPENAI_API_KEY": "${CODEX_TOKEN}"}},
                "glm": {"kind": "claude", "args": ["--model", "glm-5"], "env": {"ANTHROPIC_AUTH_TOKEN": "${ZAI_TOKEN}"}},
            },
            "presets": {"default": {"reviewers": ["claude-opus", "codex"], "orchestrator": "claude-opus", "fixer": "codex"}},
            "settings": {"checkin_sec": 7},
        }
        environ = {
            "HERDR_ENV": "1",
            "HERDR_WORKSPACE_ID": "w1",
            "HERDR_REVIEW_CONFIG": "/custom/herdr-review.yaml",
            "XDG_CONFIG_HOME": "/custom/xdg",
            "CODEX_TOKEN": "codex-secret",
            "ZAI_TOKEN": "zai-secret",
        }
        cfg = parse_config(raw, environ)
        cfg.settings.runs_dir = self.root / "runs"
        res = launch(LaunchOptions(), cfg, self.herdr, environ, self.repo, self.runner, which=which_ok, run_id="hrtest")
        tab_env = self.herdr.calls_named("tab_create")[0][4]
        self.assertEqual(tab_env["HERDR_REVIEW_CONFIG"], "/custom/herdr-review.yaml")
        self.assertEqual(tab_env["XDG_CONFIG_HOME"], "/custom/xdg")
        self.assertEqual(tab_env["CODEX_TOKEN"], "codex-secret")   # a reviewer of this run refers to it
        self.assertNotIn("ZAI_TOKEN", tab_env)                     # glm takes no part in this run
        self.assertEqual(tab_env["ANTHROPIC_AUTH_TOKEN"], "s3cret")
        self.assertEqual(tab_env["HERDR_REVIEW_RUN"], res["run_dir"])

    def test_relative_runs_dir_is_resolved_against_the_launch_cwd(self):
        sub = self.repo / "sub"
        sub.mkdir()
        self.cfg.settings.runs_dir = Path(".review-runs")
        res = launch(LaunchOptions(), self.cfg, self.herdr, ENV, sub, self.runner, which=which_ok, run_id="hrrel")
        run_dir = Path(res["run_dir"])
        self.assertTrue(run_dir.is_absolute())
        self.assertEqual(run_dir.parent.parent, (sub / ".review-runs").resolve())
        run_json = json.loads((run_dir / "run.json").read_text())
        self.assertTrue(Path(run_json["run_dir"]).is_dir())
        self.assertEqual(run_json["run_dir"], str(run_dir))
        self.assertIn(str(run_dir), (run_dir / "orchestrator.md").read_text())
        self.assertEqual(run_json["runs_dir"], str((sub / ".review-runs").resolve()))

    def test_the_run_records_its_runs_dir_and_the_orchestrator_names_itself(self):
        res = self.do_launch()
        run_json = json.loads((Path(res["run_dir"]) / "run.json").read_text())
        self.assertEqual(run_json["runs_dir"], str((self.root / "runs").resolve()))
        env = self.herdr.calls_named("tab_create")[0][4]
        self.assertEqual((env["GIT_OPTIONAL_LOCKS"], env["HERDR_REVIEW_AGENT"]), ("0", "hrtest-orch"))

    def test_claude_profiles_start_with_the_session_settings(self):
        res = self.do_launch()
        run_json = json.loads((Path(res["run_dir"]) / "run.json").read_text())
        settings = session_settings((self.root / "runs").resolve())
        self.assertEqual(run_json["reviewers"][0]["args"], ["--settings", settings, "--model", "opus"])
        self.assertEqual(run_json["reviewers"][1]["args"], ["-m", "gpt-5.5"])            # codex: untouched
        self.assertEqual(run_json["orchestrator"]["args"][:2], ["--settings", settings])

    def test_a_claude_profile_starts_without_its_add_dir_for_the_runs_directory(self):
        # Claude Code would stop the agent at its dialog for a new directory; the session settings grant it instead
        runs = self.root / "runs"
        self.cfg.profiles["claude-opus"].args = ["--model", "opus", "--add-dir", str(runs)]
        self.cfg.profiles["codex"].args = ["-m", "gpt-5.5", "--add-dir", str(runs)]
        res = self.do_launch()
        run_dir = Path(res["run_dir"])
        run_json = json.loads((run_dir / "run.json").read_text())
        expected = ["--settings", session_settings(runs.resolve()), "--model", "opus"]
        self.assertEqual(run_json["orchestrator"]["args"], expected)
        self.assertEqual(run_json["reviewers"][0]["args"], expected)
        self.assertEqual(run_json["reviewers"][1]["args"], ["-m", "gpt-5.5", "--add-dir", str(runs)])   # the codex sandbox needs it
        self.assertEqual(self.herdr.calls_named("agent_start")[0][4], expected)
        log = (run_dir / "runner.log").read_text()
        self.assertEqual(log.count(f"profile claude-opus: --add-dir {runs} left out"), 1)              # one line per profile
        self.assertNotIn("profile codex:", log)

    def test_a_relative_add_dir_counts_from_the_repository_root_not_the_launch_directory(self):
        self.cfg.profiles["claude-opus"].args = ["--model", "opus", "--add-dir", os.path.relpath(self.root / "runs", self.repo)]
        sub = self.repo / "sub"
        sub.mkdir()
        res = launch(LaunchOptions(), self.cfg, self.herdr, ENV, sub, self.runner, which=which_ok, run_id="hrtest")
        run_json = json.loads((Path(res["run_dir"]) / "run.json").read_text())
        expected = ["--settings", session_settings((self.root / "runs").resolve()), "--model", "opus"]
        self.assertEqual(run_json["orchestrator"]["args"], expected)

    def test_a_profile_with_its_own_settings_is_left_alone(self):
        self.cfg.profiles["claude-opus"].args = ["--model", "opus", "--settings=/home/me/claude.json"]
        res = self.do_launch()
        run_json = json.loads((Path(res["run_dir"]) / "run.json").read_text())
        self.assertEqual(run_json["orchestrator"]["args"], ["--model", "opus", "--settings=/home/me/claude.json"])

    def test_mcp_dialog_at_the_orchestrator_aborts_the_launch_with_the_reason(self):
        self.herdr.start_errors["hrtest-orch"] = ("agent_not_ready", "blocked during startup")
        self.herdr.screens["hrtest-orch"] = "New MCP server found in this project: dummy\n❯ Continue without using this MCP server\n"
        with self.assertRaises(LaunchError) as ctx:
            self.do_launch()
        message = str(ctx.exception)
        self.assertIn("enableAllProjectMcpServers", message)
        self.assertIn("Tab w1:t2 is left open", message)
        self.assertEqual(self.herdr.calls_named("agent_send_keys"), [])
        run_dir = next((self.root / "runs").glob("*/*-hrtest"))
        self.assertEqual(json.loads((run_dir / "status.json").read_text())["phase"], "aborted")

    def test_the_dialog_for_a_new_directory_at_the_orchestrator_aborts_the_launch_with_the_reason(self):
        self.cfg.profiles["claude-opus"].args = ["--model", "opus", "--add-dir", "/srv/data"]
        self.herdr.start_errors["hrtest-orch"] = ("agent_not_ready", "blocked during startup")
        self.herdr.screens["hrtest-orch"] = CLAUDE_ADD_DIR
        with self.assertRaises(LaunchError) as ctx:
            self.do_launch()
        message = str(ctx.exception)
        self.assertIn(f"orchestrator 'claude-opus' failed to start: {ADD_DIR_REFUSAL}", message)
        self.assertIn('"additionalDirectories"', message)                  # what to put into a profile's own settings
        self.assertIn("Tab w1:t2 is left open", message)
        self.assertEqual(self.herdr.calls_named("agent_send_keys"), [])
        self.assertEqual(self.herdr.calls_named("agent_prompt"), [])
        run_dir = next((self.root / "runs").glob("*/*-hrtest"))
        self.assertEqual(json.loads((run_dir / "status.json").read_text())["phase"], "aborted")

    def test_an_mcp_dialog_herdr_calls_idle_aborts_the_launch_without_a_key(self):
        for i, screen in enumerate((MCP_ONE, MCP_MANY)):
            with self.subTest(screen=screen.splitlines()[0]):
                herdr = FakeHerdr()                                  # agent start succeeds
                herdr.screens[f"hrmcp{i}-orch"] = screen
                with self.assertRaises(LaunchError) as ctx:
                    launch(LaunchOptions(), self.cfg, herdr, ENV, self.repo, self.runner, which=which_ok, run_id=f"hrmcp{i}")
                message = str(ctx.exception)
                self.assertIn(f"failed to start: {MCP_REFUSAL}", message)
                self.assertIn("Tab w1:t2 is left open for inspection", message)
                self.assertIn("Run directory:", message)
                self.assertEqual(herdr.calls_named("agent_send_keys"), [])
                self.assertEqual(herdr.calls_named("agent_prompt"), [])
                self.assertEqual(herdr.calls_named("tab_close"), [])
                run_dir = next((self.root / "runs").glob(f"*/*-hrmcp{i}"))
                self.assertEqual(json.loads((run_dir / "status.json").read_text())["phase"], "aborted")

    def test_a_screen_herdr_cannot_read_after_the_start_aborts_the_launch_without_a_prompt(self):
        self.herdr.reads["hrtest-orch"] = [None, None]                        # agent start succeeds, both looks fail
        with self.assertRaises(LaunchError) as ctx:
            self.do_launch()
        message = str(ctx.exception)
        self.assertIn(f"orchestrator 'claude-opus' failed to start: {MCP_UNCHECKED}", message)
        self.assertIn("Tab w1:t2 is left open for inspection", message)
        self.assertIn("Run directory:", message)
        self.assertEqual(self.herdr.calls_named("agent_prompt"), [])
        self.assertEqual(self.herdr.calls_named("agent_send_keys"), [])
        self.assertEqual(self.herdr.calls_named("tab_close"), [])
        run_dir = next((self.root / "runs").glob("*/*-hrtest"))
        status = json.loads((run_dir / "status.json").read_text())
        self.assertEqual((status["phase"], status["abort_reason"]), ("aborted", message))

    def test_one_failed_read_after_the_start_is_read_again(self):
        self.herdr.reads["hrtest-orch"] = [None, CLAUDE_IDLE]
        res = self.do_launch()
        self.assertEqual(len(self.herdr.calls_named("agent_read")), 2)
        self.assertEqual(res["orchestrator"], "hrtest-orch")
        self.assertEqual([c[1] for c in self.herdr.calls_named("agent_prompt")], ["hrtest-orch"])

    def test_an_opencode_reviewer_gets_a_private_server_and_the_runs_session_config(self):
        self.use_opencode()
        res = self.do_launch()
        run_dir = Path(res["run_dir"])
        runs_dir = (self.root / "runs").resolve()
        self.assertEqual(json.loads((run_dir / "opencode.json").read_text()), opencode_config(run_dir))
        self.assertEqual(opencode_config(run_dir)["permission"]["external_directory"], {f"{run_dir}/*": "allow"})
        self.assertTrue(run_dir.is_relative_to(runs_dir))
        run_json = json.loads((run_dir / "run.json").read_text())
        self.assertEqual(run_json["reviewers"][0]["args"], ["--standalone"])
        self.assertEqual(run_json["reviewers"][0]["env_keys"], ["OPENCODE_CONFIG_CONTENT"])
        orch_env = self.herdr.calls_named("tab_create")[0][4]
        self.assertNotIn("OPENCODE_CONFIG", orch_env)             # a claude orchestrator gets nothing of OpenCode's

    def test_a_run_without_an_opencode_agent_writes_no_session_config(self):
        res = self.do_launch()
        self.assertFalse((Path(res["run_dir"]) / "opencode.json").exists())

    def test_an_opencode_orchestrator_reads_the_session_config_under_its_profiles_env(self):
        self.use_opencode(orchestrator="mimo")
        res = self.do_launch()
        run_dir = Path(res["run_dir"])
        env = self.herdr.calls_named("tab_create")[0][4]
        self.assertEqual(env["OPENCODE_CONFIG"], str(run_dir / "opencode.json"))
        self.assertEqual(env["OPENCODE_DISABLE_PROJECT_CONFIG"], "1")
        self.assertEqual(env["OPENCODE_CONFIG_CONTENT"], MIMO_CONFIG)
        keys = list(env)
        self.assertLess(keys.index("OPENCODE_CONFIG"), keys.index("OPENCODE_CONFIG_CONTENT"))
        self.assertEqual(keys[-1], "HERDR_REVIEW_AGENT")
        self.assertEqual([k for k in keys if k.startswith("HERDR_REVIEW_LAUNCH_ENV_")], [])
        self.assertEqual(self.herdr.calls_named("agent_start")[0], ("agent_start", "hrtest-orch", "opencode", "w1:p2", ["--standalone"]))

    def test_a_variable_the_orchestrators_tab_overrides_keeps_its_launch_value(self):
        environ = {**ENV, "OPENCODE_CONFIG": "/home/me/reviewer.json"}
        own = {"kind": "opencode", "env": {"OPENCODE_CONFIG": "${OPENCODE_CONFIG}"}}
        self.use_opencode(reviewers=("mimo-own", "codex"), orchestrator="mimo", profiles={"mimo-own": own}, environ=environ)
        res = launch(LaunchOptions(), self.cfg, self.herdr, environ, self.repo, self.runner, which=which_ok, run_id="hrtest")
        env = self.herdr.calls_named("tab_create")[0][4]
        self.assertEqual(env["OPENCODE_CONFIG"], str(Path(res["run_dir"]) / "opencode.json"))
        self.assertEqual(env["HERDR_REVIEW_LAUNCH_ENV_OPENCODE_CONFIG"], "/home/me/reviewer.json")
        self.assertEqual(list(env)[-1], "HERDR_REVIEW_AGENT")

    def test_a_profiles_own_opencode_config_replaces_the_runs(self):
        self.use_opencode(orchestrator="mimo", env={"OPENCODE_CONFIG": "/home/me/opencode-review.json"})
        self.do_launch()
        self.assertEqual(self.herdr.calls_named("tab_create")[0][4]["OPENCODE_CONFIG"], "/home/me/opencode-review.json")

    def test_an_opencode_fixer_alone_still_gets_the_session_config(self):
        self.use_opencode(reviewers=("codex",), fixer="mimo")
        res = self.do_launch()
        run_dir = Path(res["run_dir"])
        self.assertTrue((run_dir / "opencode.json").is_file())
        self.assertEqual(json.loads((run_dir / "run.json").read_text())["fixer"]["args"], ["--standalone"])

    def test_a_skipped_opencode_reviewer_writes_no_session_config(self):
        self.use_opencode()
        res = launch(LaunchOptions(), self.cfg, self.herdr, ENV, self.repo, self.runner,
                     which=lambda kind: None if kind == "opencode" else which_ok(kind), run_id="hrtest")
        self.assertEqual(res["skipped"], ["mimo"])
        self.assertFalse((Path(res["run_dir"]) / "opencode.json").exists())

    def test_an_opencode_profile_that_chose_its_server_starts_as_it_says(self):
        self.use_opencode(args=["--server=http://127.0.0.1:4096"])
        res = self.do_launch()
        run_json = json.loads((Path(res["run_dir"]) / "run.json").read_text())
        self.assertEqual(run_json["reviewers"][0]["args"], ["--server=http://127.0.0.1:4096"])

    def test_the_session_config_names_a_relative_runs_dir_by_its_absolute_path(self):
        self.use_opencode()
        sub = self.repo / "sub"
        sub.mkdir()
        self.cfg.settings.runs_dir = Path(".review-runs")
        res = launch(LaunchOptions(), self.cfg, self.herdr, ENV, sub, self.runner, which=which_ok, run_id="hrrel")
        rules = json.loads((Path(res["run_dir"]) / "opencode.json").read_text())["permission"]["external_directory"]
        self.assertEqual(rules, {f"{Path(res['run_dir'])}/*": "allow"})
        self.assertTrue(Path(res["run_dir"]).is_relative_to((sub / '.review-runs').resolve()))

    def test_a_plan_file_outside_the_repository_is_copied_into_the_run_directory(self):
        plan = self.root / "plans" / "the plan.md"
        plan.parent.mkdir()
        plan.write_text("1. do the thing\n")
        res = self.do_launch(plan=str(plan))
        run_dir = Path(res["run_dir"])
        copy = run_dir / "plan" / "the plan.md"
        self.assertEqual(copy.read_text(), "1. do the thing\n")
        ref = f"{copy} (a copy of {plan.resolve()})"
        self.assertEqual(json.loads((run_dir / "run.json").read_text())["plan"], ref)
        self.assertIn(f"**Requirements / plan:** {ref}", (run_dir / "prompts" / "codex.md").read_text())
        self.assertIn(f"Plan / requirements: {ref}", (run_dir / "orchestrator.md").read_text())

    def test_a_relative_plan_path_is_read_from_the_launch_directory(self):
        plan = self.root / "plan.md"
        plan.write_text("plan\n")
        res = self.do_launch(plan="../plan.md")                   # do_launch runs from the repository root
        run_dir = Path(res["run_dir"])
        self.assertEqual((run_dir / "plan" / "plan.md").read_text(), "plan\n")

    def test_a_plan_inside_the_repository_text_or_a_missing_path_stays_as_given(self):
        for plan in ("a.txt", "docs/plan.md", "/nowhere/plan.md", "keep the retries; do not re-raise #3", "x" * 5000):
            with self.subTest(plan=plan[:40]):
                self.herdr = FakeHerdr()
                res = launch(LaunchOptions(plan=plan), self.cfg, self.herdr, ENV, self.repo, self.runner, which=which_ok,
                             run_id=f"hrp{len(plan) % 97}")
                run_dir = Path(res["run_dir"])
                self.assertFalse((run_dir / "plan").exists())
                self.assertEqual(json.loads((run_dir / "run.json").read_text())["plan"], plan)

    def test_the_session_config_keeps_a_runs_dir_with_a_space_whole(self):
        self.use_opencode()
        self.cfg.settings.runs_dir = self.root / "review runs"
        res = self.do_launch()
        rules = json.loads((Path(res["run_dir"]) / "opencode.json").read_text())["permission"]["external_directory"]
        self.assertEqual(rules, {f"{Path(res['run_dir'])}/*": "allow"})
        self.assertTrue(Path(res["run_dir"]).is_relative_to((self.root / 'review runs').resolve()))


    def use_agy(self, reviewers=("agy-rv", "codex"), orchestrator="claude-opus", fixer="claude-opus", args=None):
        """self.cfg with two agy profiles, `agy-rv` and `agy-orch`, next to the usual ones."""
        args = ["--model", "gemini-4-neon-high", "--mode", "auto"] if args is None else args
        raw = {"profiles": {**RAW["profiles"], "agy-rv": {"kind": "agy", "args": args},
                            "agy-orch": {"kind": "agy", "args": args}},
               "presets": {"default": {"reviewers": list(reviewers), "orchestrator": orchestrator, "fixer": fixer}},
               "settings": {"checkin_sec": 7}}
        self.cfg = parse_config(raw, {})
        self.cfg.settings.runs_dir = self.root / "runs"

    def launch_agy(self, run_id="hrtest", **kw):
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        if "clock" not in kw and "sleep" not in kw:
            clock = FakeClock()
            kw["clock"] = clock
            kw["sleep"] = clock.sleep
        return launch(LaunchOptions(), self.cfg, self.herdr, {**ENV, "HOME": str(home)}, self.repo, self.runner,
                      which=which_ok, run_id=run_id, **kw)

    def test_agy_agents_get_session_settings_and_the_run_directory(self):
        self.use_agy(orchestrator="agy-orch", fixer="agy-orch")
        run_dir = Path(self.launch_agy()["run_dir"])
        run_json = json.loads((run_dir / "run.json").read_text())
        for spec in (run_json["reviewers"][0], run_json["orchestrator"], run_json["fixer"]):
            settings = run_dir / "agy" / f"{spec['name']}.settings.json"
            self.assertEqual(spec["args"], ["--settings", str(settings), "--add-dir", str(run_dir),
                                            "--model", "gemini-4-neon-high", "--mode", "auto"])
            self.assertTrue(settings.is_file())
        self.assertEqual(run_json["reviewers"][1]["args"], ["-m", "gpt-5.5"])
        self.assertEqual(self.herdr.calls_named("agent_start")[0][4], run_json["orchestrator"]["args"])
        settings = json.loads((run_dir / "agy" / "hrtest-orch.settings.json").read_text())
        self.assertIn(str(self.repo.resolve()), settings["trustedWorkspaces"])
        allow = settings["permissions"]["allow"]
        for rule in ("command(herdr agent read)", "command(herdr agent send-keys)", "command(herdr agent prompt)",
                     f"command({self.runner} run)", f"command({self.runner} status)"):
            self.assertIn(rule, allow)
        self.assertFalse(any('command("' in rule for rule in allow))
        self.assertNotIn("command(herdr agent)", allow)
        for name in ("hrtest-agy-rv", "hrtest-fixer"):
            self.assertNotIn("permissions", json.loads((run_dir / "agy" / f"{name}.settings.json").read_text()))

    def test_unusable_agy_settings_stop_the_launch_before_the_run_directory(self):
        self.use_agy(args=["--settings", "missing.json"])
        with self.assertRaisesRegex(LaunchError, "profile 'agy-rv'"):
            self.launch_agy()
        self.assertFalse((self.root / "runs").exists())

    def test_a_secret_in_an_agy_profiles_settings_stays_out_of_the_run_record(self):
        self.use_agy(orchestrator="agy-orch", args=["--settings", '{"env": {"API_KEY": "s3cret-value-123"}}'])
        run_dir = Path(self.launch_agy()["run_dir"])
        for f in ("run.json", "runner.log", "orchestrator.md"):
            self.assertNotIn("s3cret-value-123", (run_dir / f).read_text())
        self.assertNotIn("s3cret-value-123", str(self.herdr.calls))

    def confirm_when(self, method: str):
        """agy writes a confirmation into the orchestrator's state, as its sensor would, when herdr's <method> is called."""
        seen: dict = {}
        start, prompt = self.herdr.agent_start, self.herdr.agent_prompt

        def confirm(name):
            (seen["dir"] / f"{name}.state.json").write_text('{"confirm": true}')

        def agent_start(name, kind, pane, args, timeout_ms=300000):
            seen["dir"] = Path(args[args.index("--settings") + 1]).parent
            if method == "agent_start":
                confirm(name)
            return start(name, kind, pane, args, timeout_ms)

        def agent_prompt(name, text, until=None, timeout_ms=None):
            if method == "agent_prompt":
                confirm(name)
                self.herdr.prompt_errors[name] = ("agent_prompt_stalled", "stalled")
            return prompt(name, text, until, timeout_ms)

        self.herdr.agent_start, self.herdr.agent_prompt = agent_start, agent_prompt

    def test_an_agy_orchestrator_that_waits_for_a_confirmation_gets_no_prompt(self):
        self.use_agy(reviewers=("codex",), orchestrator="agy-orch", fixer="codex")
        self.confirm_when("agent_start")
        with self.assertRaisesRegex(LaunchError, "no prompt was sent") as ctx:
            self.launch_agy()
        self.assertEqual(self.herdr.calls_named("agent_prompt"), [])
        # the failed launch aborted the run: answering the dialog does not revive it
        self.assertRegex(str(ctx.exception), r"Check the tab, close it with `herdr-review close [^`]+`, then launch again\.")
        self.assertNotIn("Answer it there", str(ctx.exception))

    def test_an_agy_orchestrator_on_a_login_screen_aborts_without_a_prompt(self):
        self.use_agy(reviewers=("codex",), orchestrator="agy-orch", fixer="codex")
        self.herdr.screens["hrtest-orch"] = AGY_LOGIN_METHOD
        with self.assertRaises(LaunchError) as ctx:
            self.launch_agy()
        self.assertIn(AGY_LOGIN_REFUSAL, str(ctx.exception))
        self.assertEqual(self.herdr.calls_named("agent_prompt"), [])
        self.assertEqual(self.herdr.calls_named("agent_send_keys"), [])
        run_dir = next((self.root / "runs").glob("*/*-hrtest"))
        self.assertEqual(json.loads((run_dir / "status.json").read_text())["phase"], "aborted")

    def test_a_confirmation_after_a_stalled_prompt_stops_the_retry(self):
        self.use_agy(reviewers=("codex",), orchestrator="agy-orch", fixer="codex")
        self.confirm_when("agent_prompt")
        with self.assertRaisesRegex(LaunchError, "no second prompt was sent") as ctx:
            self.launch_agy()
        self.assertNotIn("no prompt was sent", str(ctx.exception))      # the first one was: agy may be at work on it
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)

    def stall_every_prompt(self):
        """Every orchestrator prompt stalls, the retry's too."""
        prompt = self.herdr.agent_prompt

        def agent_prompt(name, text, until=None, timeout_ms=None):
            self.herdr.prompt_errors[name] = ("agent_prompt_stalled", "no activity")
            return prompt(name, text, until, timeout_ms)

        self.herdr.agent_prompt = agent_prompt

    def test_an_agy_orchestrator_that_did_not_start_working_gets_no_prompt_command(self):
        # agy may be at work on the first prompt, or wait on a dialog herdr does not see: a prompt sent by command
        # could approve that dialog
        self.use_agy(reviewers=("codex",), orchestrator="agy-orch", fixer="codex")
        self.stall_every_prompt()
        with self.assertRaises(LaunchError) as ctx:
            self.launch_agy()
        message = str(ctx.exception)
        self.assertIn("in tab w1:t2", message)
        self.assertNotIn("Re-prompt by hand", message)
        self.assertNotIn("herdr agent prompt", message)
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 2)

    def test_another_orchestrator_that_did_not_start_working_gets_the_prompt_command(self):
        self.use_agy(reviewers=("codex",), orchestrator="claude-opus", fixer="codex")
        self.stall_every_prompt()
        with self.assertRaises(LaunchError) as ctx:
            self.launch_agy()
        self.assertIn("Re-prompt by hand:\n  herdr agent prompt hrtest-orch", str(ctx.exception))

    def test_only_agy_agents_get_agys_rules(self):
        self.use_agy(fixer="agy-rv")
        run_dir = Path(self.launch_agy()["run_dir"])
        self.assertIn("## Antigravity CLI", (run_dir / "prompts" / "agy-rv.md").read_text())
        self.assertNotIn("Antigravity CLI", (run_dir / "prompts" / "codex.md").read_text())
        orch = (run_dir / "orchestrator.md").read_text()
        self.assertIn("keeps `.git` read-only", orch)               # in the fixer's task skeletons
        self.assertNotIn("`run wait` always does", orch)            # a claude orchestrator
        self.use_agy(reviewers=("codex",), orchestrator="agy-orch", fixer="codex")
        orch = (Path(self.launch_agy(run_id="hragyo")["run_dir"]) / "orchestrator.md").read_text()
        self.assertIn("`run wait` always does", orch)
        self.assertNotIn("keeps `.git` read-only", orch)

    def test_hints_quote_runner_path_only_when_needed(self):
        safe = self.do_launch()
        self.assertEqual(safe["hints"]["status"], f"{self.runner} status latest")

        spaced = self.root / "my plugin" / "herdr-review"
        spaced.parent.mkdir()
        spaced.write_text("#!/bin/sh\nexit 0\n")
        res = launch(LaunchOptions(), self.cfg, FakeHerdr(), ENV, self.repo, spaced, which=which_ok, run_id="hrsp01")
        self.assertEqual(res["hints"]["status"], f"'{spaced}' status latest")

    def test_launch_uses_semantic_tab_title_and_explicit_title_flag(self):
        # Default fallback from branch feat/x -> tab_title "x", label "rv x: orch"
        res_default = self.do_launch(description="Added the thing")
        run_dir_default = Path(res_default["run_dir"])
        self.assertEqual(res_default["tab_title"], "x")
        self.assertEqual(res_default["tab_label"], "rv x: orch")
        self.assertEqual(self.herdr.calls_named("tab_create")[-1][3], "rv x: orch")
        run_json_default = json.loads((run_dir_default / "run.json").read_text(encoding="utf-8"))
        status_default = json.loads((run_dir_default / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(run_json_default["tab_title"], "x")
        self.assertEqual(status_default["tab_title"], "x")
        self.assertEqual(status_default["orchestrator"]["tab_label"], "rv x: orch")
        self.assertEqual(status_default["orchestrator"]["terminal_id"], "term_fake_2")

        # Explicit LaunchOptions(title="auth retry") -> tab_title "auth retry", label "rv auth retry: orch"
        herdr2 = FakeHerdr()
        res_explicit = launch(
            LaunchOptions(title="auth retry", description="Ignored desc"),
            self.cfg, herdr2, ENV, self.repo, self.runner, which=which_ok, run_id="hrauth",
        )
        run_dir_explicit = Path(res_explicit["run_dir"])
        self.assertEqual(res_explicit["tab_title"], "auth retry")
        self.assertEqual(res_explicit["tab_label"], "rv auth retry: orch")
        self.assertEqual(herdr2.calls_named("tab_create")[-1][3], "rv auth retry: orch")
        run_json_explicit = json.loads((run_dir_explicit / "run.json").read_text(encoding="utf-8"))
        status_explicit = json.loads((run_dir_explicit / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(run_json_explicit["tab_title"], "auth retry")
        self.assertEqual(status_explicit["tab_title"], "auth retry")
        self.assertEqual(status_explicit["orchestrator"]["tab_label"], "rv auth retry: orch")
        self.assertEqual(status_explicit["orchestrator"]["terminal_id"], "term_fake_2")

    def test_launch_forwards_clock_sleep_and_agy_poll_sec_for_agy_orchestrator(self):
        self.use_agy(reviewers=("codex",), orchestrator="agy-orch", fixer="codex")
        seen: dict = {}
        orig_start = self.herdr.agent_start
        orig_prompt = self.herdr.agent_prompt

        def on_sleep(t: float) -> None:
            if t == 0.1 and "dir" in seen:
                (seen["dir"] / "hrpol1-orch.state.json").write_text(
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

        self.herdr.agent_start = start_hook
        self.herdr.agent_prompt = prompt_hook

        res = self.launch_agy(run_id="hrpol1", clock=clock, sleep=clock.sleep, agy_poll_sec=0.05)
        self.assertEqual(res["orchestrator"], "hrpol1-orch")
        self.assertEqual(clock.sleeps, [0.05, 0.05])
        self.assertEqual(clock.t, 0.1)
        self.assertEqual(len(self.herdr.calls_named("agent_prompt")), 1)

    def test_cmd_launch_wires_herdr_review_poll_sec_to_agy_poll_sec(self):
        fake_res = {
            "run_id": "hrpoll", "run_dir": "/r/hrpoll", "orchestrator": "hrpoll-orch",
            "tab": "w1:t2", "pane": "w1:p2", "tab_title": "x", "tab_label": "rv x: orch",
            "reviewers": ["codex"], "skipped": [], "base": "master", "merge_base": "0" * 40,
            "scope": "commits", "uncommitted": [], "untracked": None, "autodecide": False, "layout": "tabs",
            "warnings": [], "hints": {"focus": "f", "status": "s"},
        }
        args = build_parser().parse_args(["launch", "--json"])
        for env_extra, expected in (
            ({}, None),
            ({"HERDR_REVIEW_POLL_SEC": "0.01"}, 0.01),
            ({"HERDR_REVIEW_POLL_SEC": "5.0"}, agy.READY_POLL_SEC),
        ):
            with self.subTest(env=env_extra):
                with mock.patch("herdr_review.cli.load_config", return_value=self.cfg), \
                        mock.patch("herdr_review.cli.launch", return_value=fake_res) as mock_launch, \
                        redirect_stdout(io.StringIO()):
                    rc = cmd_launch(args, {**ENV, **env_extra})
                self.assertEqual(rc, 0)
                self.assertEqual(mock_launch.call_args.kwargs["agy_poll_sec"], expected)

if __name__ == "__main__":
    unittest.main()
