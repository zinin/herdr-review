import json
import re
import shlex
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from herdr_review import PROMPTS_DIR, agy


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.home = root / "home"
        (self.home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        self.repo = root / "my repo"
        self.repo.mkdir()
        self.run_dir = root / "runs dir" / "r1"
        self.runner = root / "plugin dir" / "herdr-review"

    def prepare(self, args=(), repo=None):
        out = agy.prepare(self.run_dir, repo or self.repo, self.runner, "hr-rv", list(args), self.home)
        return out, json.loads(agy.settings_path(self.run_dir, "hr-rv").read_text())

    def command_words(self, settings: dict) -> list[str]:
        return shlex.split(settings["statusLine"]["command"])

    def test_prepare_writes_the_session_settings_and_returns_the_arguments(self):
        args, settings = self.prepare(["--model", "gemini-4-neon-high", "--mode", "auto", "--add-dir", "~/extra"])
        path = self.run_dir / "agy" / "hr-rv.settings.json"
        self.assertEqual(args, ["--settings", str(path), "--add-dir", str(self.run_dir), "--model", "gemini-4-neon-high",
                                "--mode", "auto", "--add-dir", str(self.home / "extra")])
        self.assertEqual(set(settings), {"trustedWorkspaces", "statusLine"})
        self.assertEqual(settings["trustedWorkspaces"], [str(self.repo)])
        self.assertEqual(settings["statusLine"]["type"], "command")
        self.assertEqual(self.command_words(settings),
                         [str(self.runner), "sensor", str(self.run_dir / "agy" / "hr-rv.state.json")])
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_a_symlinked_repository_is_trusted_by_both_paths(self):
        link = self.repo.parent / "link"
        link.symlink_to(self.repo)
        self.assertEqual(self.prepare(repo=link)[1]["trustedWorkspaces"], [str(link), str(self.repo)])

    def test_the_chain_is_the_users_status_line_which_is_left_as_it_was(self):
        user = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        user.write_text(json.dumps({"statusLine": {"type": "command", "command": "~/line.sh"}}))
        before = user.read_text()
        self.assertEqual(self.command_words(self.prepare()[1])[-2:], ["--chain", "~/line.sh"])
        self.assertEqual(user.read_text(), before)

    def test_a_missing_or_broken_user_status_line_means_no_chain(self):
        user = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        for content in (None, "{", "[]", '{"statusLine": "x"}', '{"statusLine": {"type": "off", "command": "x"}}',
                        '{"statusLine": {"type": "command", "command": ""}}'):
            with self.subTest(content=content):
                if content is not None:
                    user.write_text(content)
                self.assertEqual(len(self.command_words(self.prepare()[1])), 3)

    def test_a_status_line_without_a_type_is_chained(self):
        # agy's `type` defaults to "command"
        user = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        user.write_text(json.dumps({"statusLine": {"command": "~/line.sh"}}))
        self.assertEqual(self.command_words(self.prepare()[1])[-2:], ["--chain", "~/line.sh"])

    def test_a_disabled_status_line_is_not_chained(self):
        # agy does not run the command of a status line with `"enabled": false`
        user = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        user.write_text(json.dumps({"statusLine": {"type": "command", "command": "~/line.sh", "enabled": False}}))
        self.assertEqual(len(self.command_words(self.prepare()[1])), 3)

    def test_the_sensors_status_line_is_enabled_even_where_the_profile_disabled_its_own(self):
        settings = self.prepare(["--settings", '{"statusLine": {"command": "mine.sh", "enabled": false}}'])[1]
        self.assertIs(settings["statusLine"].get("enabled"), True)

    def test_the_profiles_settings_are_merged_inline_or_from_a_file(self):
        base = {"permissions": {"allow": ["command(git)"]}, "trustedWorkspaces": ["/other"],
                "statusLine": {"type": "command", "command": "mine.sh"}}
        (self.repo / "rel.json").write_text(json.dumps(base))
        for given in (["--settings", json.dumps(base)], [f"--settings={self.repo / 'rel.json'}"],
                      ["--settings", "rel.json"]):
            with self.subTest(given=given):
                args, settings = self.prepare([*given, "--mode", "auto"])
                self.assertEqual(args.count("--settings"), 1)
                self.assertFalse([a for a in args if a.startswith("--settings=")])
                self.assertEqual(args[-2:], ["--mode", "auto"])
                self.assertEqual(settings["permissions"], base["permissions"])
                self.assertEqual(settings["trustedWorkspaces"], ["/other", str(self.repo)])
                self.assertEqual(self.command_words(settings)[-2:], ["--chain", "mine.sh"])

    def test_a_tilde_is_expanded_in_both_forms(self):
        (self.home / "mine.json").write_text('{"a": 1}')
        args, settings = self.prepare(["--add-dir=~/x", "--settings", "~/mine.json"])
        self.assertEqual(args[4:], [f"--add-dir={self.home / 'x'}"])
        self.assertEqual(settings["a"], 1)

    def test_the_last_settings_wins(self):
        settings = self.prepare(["--settings", '{"a": 1}', "--settings", '{"b": 2}'])[1]
        self.assertEqual((settings.get("a"), settings.get("b")), (None, 2))

    def test_settings_that_cannot_be_used_are_an_error(self):
        (self.repo / "list.json").write_text("[1]")
        for value in ("nope.json", "list.json", "{broken"):
            with self.subTest(value=value), self.assertRaises(agy.AgyError):
                self.prepare(["--settings", value])
        with self.assertRaises(agy.AgyError):
            agy.split_settings(["--settings"])

    def test_json_settings_that_are_not_an_object_are_an_error_that_leaves_them_out(self):
        # a JSON array, or a JSON string after a YAML quoting slip, is no file path to print in a message
        for value in ('["s3cret"]', '"{\\"k\\": \\"s3cret\\"}"'):
            with self.subTest(value=value):
                with self.assertRaises(agy.AgyError) as ctx:
                    self.prepare(["--settings", value])
                self.assertEqual(str(ctx.exception), "--settings: not a JSON object")

    def test_an_orchestrator_may_run_its_herdr_and_runner_commands_without_asking(self):
        # Seen live: auto mode asked about the orchestrator's `run finish`, with nobody to answer.
        runner = self.home.parent / "plugin" / "herdr-review"
        user = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        user.write_text(json.dumps({"permissions": {"allow": ["mcp(x/y)"], "deny": ["command(rm -rf)"]}}))
        before = user.read_text()
        agy.prepare(self.run_dir, self.repo, runner, "hr-orch",
                    ["--settings", '{"permissions": {"ask": ["command(curl)"]}}'], self.home, orchestrator=True)
        perms = json.loads(agy.settings_path(self.run_dir, "hr-orch").read_text())["permissions"]
        r = str(runner)
        self.assertEqual(perms["allow"], ["mcp(x/y)", "command(herdr agent read)", "command(herdr agent send-keys)",
                                          "command(herdr agent prompt)", f"command({r} run)", f"command({r} status)"])
        self.assertFalse(any('command("' in rule for rule in perms["allow"]))
        self.assertNotIn("command(herdr agent)", perms["allow"])     # agy matches by word prefix: `herdr agent start` too
        self.assertEqual((perms["ask"], perms["deny"]), (["command(curl)"], ["command(rm -rf)"]))
        self.assertNotIn("exclusive", json.dumps(perms))      # it would allow any command
        self.assertEqual(user.read_text(), before)

    def test_runner_paths_with_spaces_or_metacharacters_omit_broken_prefix_rules(self):
        for bad in (self.runner, "/opt/a)b/herdr-review", "/opt/$x/herdr-review", ""):
            with self.subTest(runner=str(bad)):
                self.assertEqual(
                    agy.orchestrator_rules(bad),
                    ["command(herdr agent read)", "command(herdr agent send-keys)", "command(herdr agent prompt)"],
                )
                self.assertEqual(agy.delegate_rules(bad), [])
        # When delegate_rules returns [], prepare leaves base permissions untouched.
        agy.prepare(
            self.run_dir, self.repo, self.runner, "hr-del-space",
            ["--settings", '{"permissions": {"allow": ["command(git)"]}}'],
            self.home, orchestrator=False, extra_allow=agy.delegate_rules(self.runner),
        )
        perms = json.loads(agy.settings_path(self.run_dir, "hr-del-space").read_text())["permissions"]
        self.assertEqual(perms, {"allow": ["command(git)"]})

    def test_runner_paths_starting_with_regex_prefix_omit_prefix_rules(self):
        for bad in ("regex:herdr-review", "REGEX:herdr-review"):
            with self.subTest(runner=bad):
                rules = agy.orchestrator_rules(bad)
                self.assertEqual(
                    rules,
                    ["command(herdr agent read)", "command(herdr agent send-keys)", "command(herdr agent prompt)"],
                )
                self.assertFalse(any("regex:" in rule.lower() for rule in rules))
                self.assertEqual(agy.delegate_rules(bad), [])

    def test_every_herdr_agent_command_of_the_orchestrators_prompts_is_allowed(self):
        # a subcommand a prompt names and no rule allows would leave the orchestrator asking with nobody to answer
        prefixes = [re.fullmatch(r"command\((.*)\)", rule).group(1).split()
                    for rule in agy.orchestrator_rules(self.runner)]
        named = set()
        for name in ("orchestrator.md", "agy-orchestrator.md", "supervise-reviewers.md"):
            named |= set(re.findall(r"herdr agent ([a-z-]+)", (PROMPTS_DIR / name).read_text(encoding="utf-8")))
        self.assertTrue(named)
        for sub in sorted(named):
            with self.subTest(sub=sub):
                words = ["herdr", "agent", sub]
                self.assertTrue(any(words[:len(prefix)] == prefix for prefix in prefixes))

    def test_a_worker_gets_no_permission_rules(self):
        self.assertNotIn("permissions", self.prepare()[1])

    def test_delegate_rules_and_extra_allow_merge_permissions_without_orchestrator(self):
        rules = agy.delegate_rules("/opt/hr/bin/herdr-review")
        self.assertEqual(rules, [
            "command(/opt/hr/bin/herdr-review run finish)",
            "command(/opt/hr/bin/herdr-review run fail)",
            "command(/opt/hr/bin/herdr-review run notify)",
            "command(/opt/hr/bin/herdr-review run phase)",
        ])
        self.assertTrue(all("exclusive" not in r for r in rules))

        runner = self.home.parent / "plugin" / "herdr-review"
        user = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        user.write_text(json.dumps({"permissions": {"allow": ["mcp(x/y)"], "deny": ["command(rm -rf)"]}}))
        before = user.read_text()
        runner_rules = agy.delegate_rules(runner)
        agy.prepare(
            self.run_dir,
            self.repo,
            runner,
            "hr-del",
            ["--settings", '{"permissions": {"allow": ["command(git)"], "ask": ["command(curl)"]}}'],
            self.home,
            orchestrator=False,
            extra_allow=runner_rules,
        )
        perms = json.loads(agy.settings_path(self.run_dir, "hr-del").read_text())["permissions"]
        self.assertEqual(perms["allow"], ["mcp(x/y)", "command(git)", *runner_rules])
        self.assertEqual((perms["ask"], perms["deny"]), (["command(curl)"], ["command(rm -rf)"]))
        self.assertNotIn("command(herdr agent read)", perms["allow"])
        self.assertEqual(user.read_text(), before)

    def test_a_secret_in_the_profiles_settings_stays_out_of_the_arguments(self):
        args, _ = self.prepare(["--settings", '{"env": {"API_KEY": "s3cret-value"}}'])
        self.assertNotIn("s3cret-value", " ".join(args))

    def test_the_status_line_command_survives_spaces_and_quotes(self):
        self.runner.parent.mkdir()
        self.runner.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$(dirname "$0")/argv"\n')
        self.runner.chmod(0o755)
        state = self.run_dir / "agy" / "s.state.json"
        subprocess.run(["sh", "-c", agy.sensor_command(self.runner, state, "echo 'a b'")], check=True)
        self.assertEqual((self.runner.parent / "argv").read_text().splitlines(),
                         ["sensor", str(state), "--chain", "echo 'a b'"])


class StateTest(unittest.TestCase):
    def test_a_missing_or_unusable_state_file_is_no_state(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(agy.read_state(Path(d), "a"))
            path = agy.state_path(Path(d), "a")
            path.parent.mkdir()
            for content in ("", "[]", "{"):
                path.write_text(content)
                self.assertIsNone(agy.read_state(Path(d), "a"))
            path.write_text('{"confirm": true}')
            self.assertEqual(agy.read_state(Path(d), "a"), {"confirm": True})

    def test_only_a_confirm_of_true_is_a_confirmation(self):
        for state, expected in ((None, False), ({}, False), ({"confirm": False}, False), ({"confirm": "true"}, False),
                                ({"confirm": 1}, False), ({"confirm": True}, True)):
            with self.subTest(state=state):
                self.assertIs(agy.confirms(state), expected)

    def test_the_busy_line_names_what_agy_waits_for(self):
        cases = (
            ({"tasks": 1}, "agy: 1 background task"),
            ({"tasks": 2, "agent_state": "idle"}, "agy: 2 background tasks"),
            ({"tasks": 1, "subagents": 1}, "agy: 1 background task, 1 subagent"),
            ({"pending_input": 2}, "agy: 2 queued prompts"),
            ({"agent_state": "tool_use"}, "agy: tool_use"),
            ({"agent_state": "authenticating"}, "agy: authenticating"),
            ({"agent_state": "reviewing"}, "agy: reviewing"),
            ({"agent_state": "initializing"}, "agy: initializing"),
            ({"agent_state": "idle"}, None),
            ({"agent_state": "error"}, None),                        # a quota or API failure is no work
            ({"tasks": 1, "agent_state": "error"}, "agy: 1 background task"),
            ({}, None),
        )
        for state, line in cases:
            with self.subTest(state=state):
                self.assertEqual(agy.busy_line(state), line)


class FakeClock:
    def __init__(self, on_sleep=None, max_sleeps: int = 1000):
        self.t = 0.0
        self.sleeps: list[float] = []
        self._on_sleep = on_sleep
        self._max_sleeps = max_sleeps

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError(f"negative sleep duration: {seconds}")
        if len(self.sleeps) >= self._max_sleeps:
            raise AssertionError(f"busy-spin detected after {self._max_sleeps} sleeps (last={seconds})")
        self.sleeps.append(seconds)
        self.t = round(self.t + seconds, 9)
        if self._on_sleep is not None:
            self._on_sleep(self.t)


class WaitForStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name)
        self.agent = "hr-rv"

    def write_state(self, state: dict) -> None:
        path = agy.state_path(self.run_dir, self.agent)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state), encoding="utf-8")

    def test_wait_for_state_returns_immediately_when_settled(self):
        expected = {"agent_state": "idle", "context_window": 1000000, "confirm": False, "seq": 1}
        self.write_state(expected)
        clock = FakeClock()
        alive_calls = 0

        def check_alive() -> bool:
            nonlocal alive_calls
            alive_calls += 1
            return True

        res = agy.wait_for_state(
            self.run_dir, self.agent, check_alive=check_alive, clock=clock, sleep=clock.sleep,
        )
        self.assertEqual(res, agy.ReadyResult("ready", expected))
        self.assertEqual(clock.t, 0.0)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(alive_calls, 0)

    def test_wait_for_state_waits_for_file_then_settle_after_startup_states_and_zero_context(self):
        timeline = {
            1.0: {"agent_state": "authenticating", "context_window": 0, "seq": 1},
            1.25: {"agent_state": "initializing", "context_window": 1000000, "seq": 2},
            1.5: {"agent_state": "idle", "context_window": 0, "seq": 3},
            2.25: {"agent_state": "idle", "context_window": 1000000, "seq": 4},
        }
        clock = FakeClock(on_sleep=lambda t: self.write_state(timeline[t]) if t in timeline else None)

        res = agy.wait_for_state(self.run_dir, self.agent, clock=clock, sleep=clock.sleep)
        self.assertEqual(res, agy.ReadyResult("ready", timeline[2.25]))
        self.assertEqual(clock.t, 2.25)

    def test_wait_for_state_accepts_legacy_fixture_without_context_window_key(self):
        expected = {"agent_state": "idle", "confirm": False}
        self.write_state(expected)
        clock = FakeClock()

        res = agy.wait_for_state(self.run_dir, self.agent, clock=clock, sleep=clock.sleep)
        self.assertEqual(res, agy.ReadyResult("ready", expected))
        self.assertEqual(clock.t, 0.0)

    def test_wait_for_state_returns_ready_immediately_when_confirm_true_even_with_zero_context(self):
        for state in (
            {"agent_state": "idle", "confirm": True, "context_window": 0},
            {"agent_state": "initializing", "confirm": True, "context_window": 0},
        ):
            with self.subTest(state=state):
                self.write_state(state)
                clock = FakeClock()
                res = agy.wait_for_state(self.run_dir, self.agent, clock=clock, sleep=clock.sleep)
                self.assertEqual(res, agy.ReadyResult("ready", state))
                self.assertEqual(clock.t, 0.0)

    def test_wait_for_state_caps_settle_wait_at_10s_and_returns_ready_not_timeout(self):
        unsettled = {"agent_state": "idle", "context_window": 0}
        with self.subTest(case="10s_settle_cap"):
            clock = FakeClock(on_sleep=lambda t: self.write_state(unsettled) if t == 1.0 else None)
            res = agy.wait_for_state(self.run_dir, self.agent, clock=clock, sleep=clock.sleep)
            self.assertEqual(res, agy.ReadyResult("ready", unsettled))
            self.assertEqual(clock.t, 11.0)

        with self.subTest(case="overall_deadline_caps_settle_still_ready"):
            agy.state_path(self.run_dir, self.agent).unlink(missing_ok=True)
            clock = FakeClock(on_sleep=lambda t: self.write_state(unsettled) if t == 25.0 else None)
            res = agy.wait_for_state(self.run_dir, self.agent, clock=clock, sleep=clock.sleep)
            self.assertEqual(res, agy.ReadyResult("ready", unsettled))
            self.assertEqual(clock.t, 30.0)

    def test_wait_for_state_exits_early_via_check_alive_scheduled_after_liveness_sec(self):
        with self.subTest(case="exits_on_first_liveness_check"):
            clock = FakeClock()
            call_times: list[float] = []

            def check_alive() -> bool:
                call_times.append(clock.t)
                return False

            res = agy.wait_for_state(
                self.run_dir, self.agent, check_alive=check_alive, clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.ReadyResult("exited", None))
            self.assertEqual(call_times, [2.0])
            self.assertEqual(clock.t, 2.0)

        with self.subTest(case="transient_true_then_false"):
            clock = FakeClock()
            call_times = []
            answers = iter([True, False])

            def check_alive_transient() -> bool:
                call_times.append(clock.t)
                return next(answers)

            res = agy.wait_for_state(
                self.run_dir, self.agent, check_alive=check_alive_transient, clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.ReadyResult("exited", None))
            self.assertEqual(call_times, [2.0, 4.0])
            self.assertEqual(clock.t, 4.0)

    def test_wait_for_state_does_not_sleep_negative_when_check_alive_crosses_deadline(self):
        with self.subTest(case="timeout_when_no_file"):
            clock = FakeClock()

            def slow_alive() -> bool:
                clock.t += 35.0
                return True

            res = agy.wait_for_state(
                self.run_dir, self.agent, check_alive=slow_alive, clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.ReadyResult("timeout", None))

        with self.subTest(case="ready_when_file_written_during_check_alive"):
            settled = {"agent_state": "idle", "context_window": 1000000, "seq": 1}
            clock = FakeClock()

            def slow_alive_writes() -> bool:
                clock.t += 35.0
                self.write_state(settled)
                return True

            res = agy.wait_for_state(
                self.run_dir, self.agent, check_alive=slow_alive_writes, clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.ReadyResult("ready", settled))

    def test_wait_for_state_returns_timeout_after_30s_when_file_never_appears(self):
        clock = FakeClock()
        calls = 0

        def check_alive() -> bool:
            nonlocal calls
            calls += 1
            return True

        res = agy.wait_for_state(
            self.run_dir, self.agent, check_alive=check_alive, clock=clock, sleep=clock.sleep,
        )
        self.assertEqual(res, agy.ReadyResult("timeout", None))
        self.assertEqual(clock.t, 30.0)
        self.assertGreater(calls, 0)

    def test_wait_for_state_exits_immediately_when_check_alive_false_with_unsettled_state_file(self):
        for unsettled in (
            {"agent_state": "idle", "context_window": 0},
            {"agent_state": "authenticating", "context_window": 0},
        ):
            with self.subTest(state=unsettled):
                self.write_state(unsettled)
                clock = FakeClock()
                call_times: list[float] = []

                def check_alive() -> bool:
                    call_times.append(clock.t)
                    return False

                res = agy.wait_for_state(
                    self.run_dir, self.agent, check_alive=check_alive, clock=clock, sleep=clock.sleep,
                )
                self.assertEqual(res, agy.ReadyResult("exited", None))
                self.assertEqual(call_times, [2.0])
                self.assertEqual(clock.t, 2.0)

    def test_wait_for_state_guards_against_non_positive_poll_sec(self):
        for bad_poll in (0.0, -0.5):
            with self.subTest(poll_sec=bad_poll):
                clock = FakeClock()
                res = agy.wait_for_state(
                    self.run_dir, self.agent, timeout_sec=1.0, poll_sec=bad_poll, clock=clock, sleep=clock.sleep,
                )
                self.assertEqual(res, agy.ReadyResult("timeout", None))
                self.assertEqual(clock.t, 1.0)
                self.assertTrue(all(s > 0 for s in clock.sleeps))

    def test_is_settled_ready_handles_unhashable_agent_state(self):
        self.assertTrue(agy.is_settled_ready({"agent_state": [], "context_window": 1000000}))
        self.assertTrue(agy.is_settled_ready({"agent_state": {}, "context_window": 1000000}))
        self.assertFalse(agy.is_settled_ready({"agent_state": ["authenticating"], "context_window": 0}))

    def test_wait_for_state_ignores_latched_settle_deadline_after_file_disappears(self):
        unsettled = {"agent_state": "idle", "context_window": 0, "seq": 1}
        settled = {"agent_state": "idle", "context_window": 1000000, "seq": 2}

        with self.subTest(case="disappears_and_never_reappears"):
            def step(t: float) -> None:
                if t == 1.0:
                    self.write_state(unsettled)
                elif t == 5.0:
                    agy.state_path(self.run_dir, self.agent).unlink(missing_ok=True)

            clock = FakeClock(on_sleep=step)
            res = agy.wait_for_state(self.run_dir, self.agent, clock=clock, sleep=clock.sleep)
            self.assertEqual(res, agy.ReadyResult("timeout", None))
            self.assertEqual(clock.t, 30.0)

        with self.subTest(case="disappears_then_reappears_settled_after_settle_deadline"):
            agy.state_path(self.run_dir, self.agent).unlink(missing_ok=True)

            def step_reappear(t: float) -> None:
                if t == 1.0:
                    self.write_state(unsettled)
                elif t == 5.0:
                    agy.state_path(self.run_dir, self.agent).unlink(missing_ok=True)
                elif t == 15.0:
                    self.write_state(settled)

            clock = FakeClock(on_sleep=step_reappear)
            res = agy.wait_for_state(self.run_dir, self.agent, clock=clock, sleep=clock.sleep)
            self.assertEqual(res, agy.ReadyResult("ready", settled))
            self.assertEqual(clock.t, 15.0)


class ConfirmPromptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name)
        self.agent = "hr-rv"

    def write_state(self, state: dict) -> None:
        path = agy.state_path(self.run_dir, self.agent)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state), encoding="utf-8")

    def unlink_state(self) -> None:
        agy.state_path(self.run_dir, self.agent).unlink(missing_ok=True)

    def test_prompt_status_precedence_and_stale_snapshot_filtering(self):
        self.assertEqual(agy.prompt_status(None), "missing")

        # confirm takes precedence over tool_use
        before = {"agent_state": "idle", "seq": 1}
        self.assertEqual(
            agy.prompt_status({"agent_state": "tool_use", "confirm": True, "seq": 2}, before_state=before),
            "confirm",
        )

        # startup states count as idle for prompt_status while busy_line stays unchanged
        for startup in ("authenticating", "initializing"):
            st = {"agent_state": startup, "seq": 2}
            self.assertEqual(agy.prompt_status(st, before_state=before), "idle")
            self.assertEqual(agy.busy_line(st), f"agy: {startup}")

        # same seq as before_state is stale -> idle even for error / working / tasks
        for stale in (
            {"agent_state": "error", "seq": 5},
            {"agent_state": "working", "seq": 5},
            {"agent_state": "idle", "tasks": 1, "seq": 5},
        ):
            with self.subTest(stale=stale):
                self.assertEqual(agy.prompt_status(stale, before_state=dict(stale)), "idle")

        # without seq, equal dict to before_state -> idle
        no_seq = {"agent_state": "working", "tasks": 1}
        self.assertEqual(agy.prompt_status(dict(no_seq), before_state=no_seq), "idle")

        # unchanged pre-existing tasks/subagents/pending_input on new seq -> idle; increase -> working
        prior_tasks = {"agent_state": "idle", "tasks": 1, "subagents": 1, "pending_input": 0, "seq": 1}
        self.assertEqual(
            agy.prompt_status(
                {"agent_state": "idle", "tasks": 1, "subagents": 1, "pending_input": 0, "seq": 2},
                before_state=prior_tasks,
            ),
            "idle",
        )
        self.assertEqual(
            agy.prompt_status(
                {"agent_state": "idle", "tasks": 2, "subagents": 1, "pending_input": 0, "seq": 2},
                before_state=prior_tasks,
            ),
            "working",
        )
        self.assertEqual(
            agy.prompt_status(
                {"agent_state": "idle", "tasks": 1, "subagents": 2, "pending_input": 0, "seq": 2},
                before_state=prior_tasks,
            ),
            "working",
        )
        self.assertEqual(
            agy.prompt_status(
                {"agent_state": "idle", "tasks": 1, "subagents": 1, "pending_input": 1, "seq": 2},
                before_state=prior_tasks,
            ),
            "working",
        )

        # active work states on new seq -> working
        for active in ("working", "reviewing", "tool_use"):
            with self.subTest(agent_state=active):
                self.assertEqual(
                    agy.prompt_status({"agent_state": active, "seq": 2}, before_state=before),
                    "working",
                )

        # fresh error on new seq -> error
        self.assertEqual(
            agy.prompt_status({"agent_state": "error", "seq": 2}, before_state=before),
            "error",
        )

    def test_confirm_prompt_returns_immediately_on_fresh_working_confirm_or_error(self):
        before = {"agent_state": "idle", "seq": 1}
        cases = (
            ({"agent_state": "working", "seq": 2}, "working"),
            ({"agent_state": "tool_use", "confirm": True, "seq": 2}, "confirm"),
            ({"agent_state": "error", "seq": 2}, "error"),
        )
        for state, expected in cases:
            with self.subTest(expected=expected):
                self.write_state(state)
                clock = FakeClock()
                res = agy.confirm_prompt(
                    self.run_dir, self.agent, herdr_ok=True, before_state=before, clock=clock, sleep=clock.sleep,
                )
                self.assertEqual(res, agy.PromptCheck(expected, state))
                self.assertEqual(clock.t, 0.0)
                self.assertEqual(clock.sleeps, [])

    def test_confirm_prompt_ignores_stale_error_and_waits_for_working_or_stalls(self):
        before = {"agent_state": "error", "seq": 5}
        working = {"agent_state": "working", "seq": 7}

        with self.subTest(case="same_seq_then_working"):
            self.write_state(before)
            clock = FakeClock(on_sleep=lambda t: self.write_state(working) if t == 1.0 else None)
            res = agy.confirm_prompt(
                self.run_dir, self.agent, herdr_ok=True, before_state=before, clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.PromptCheck("working", working))
            self.assertEqual(clock.t, 1.0)

        with self.subTest(case="focus_bumps_seq_with_error_then_working"):
            bumped_error = {"agent_state": "error", "seq": 6}
            self.write_state(before)

            def step(t: float) -> None:
                if t == 0.5:
                    self.write_state(bumped_error)
                elif t == 1.0:
                    self.write_state(working)

            clock = FakeClock(on_sleep=step)
            res = agy.confirm_prompt(
                self.run_dir, self.agent, herdr_ok=True, before_state=before, clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.PromptCheck("working", working))
            self.assertEqual(clock.t, 1.0)

        with self.subTest(case="carried_over_error_persists_to_deadline"):
            bumped_error = {"agent_state": "error", "seq": 6}
            self.write_state(bumped_error)
            clock = FakeClock()
            res = agy.confirm_prompt(
                self.run_dir, self.agent, herdr_ok=True, before_state=before, clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.PromptCheck("stalled", bumped_error))
            self.assertEqual(clock.t, 15.0)

        with self.subTest(case="error_to_idle_to_fresh_error"):
            idle = {"agent_state": "idle", "seq": 6}
            fresh_error = {"agent_state": "error", "seq": 7}
            self.write_state(before)

            def step_fresh_error(t: float) -> None:
                if t == 0.5:
                    self.write_state(idle)
                elif t == 1.0:
                    self.write_state(fresh_error)

            clock = FakeClock(on_sleep=step_fresh_error)
            res = agy.confirm_prompt(
                self.run_dir, self.agent, herdr_ok=True, before_state=before, clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.PromptCheck("error", fresh_error))
            self.assertEqual(clock.t, 1.0)

    def test_confirm_prompt_stalls_after_15s_when_sensor_stays_idle_on_herdr_ok(self):
        idle = {"agent_state": "idle", "seq": 1}
        self.write_state(idle)
        clock = FakeClock()
        res = agy.confirm_prompt(
            self.run_dir, self.agent, herdr_ok=True, before_state=idle, clock=clock, sleep=clock.sleep,
        )
        self.assertEqual(res, agy.PromptCheck("stalled", idle))
        self.assertEqual(clock.t, 15.0)

    def test_confirm_prompt_falls_back_when_state_file_disappears_on_herdr_ok(self):
        before = {"agent_state": "idle", "seq": 1}
        self.unlink_state()
        clock = FakeClock()
        res = agy.confirm_prompt(
            self.run_dir, self.agent, herdr_ok=True, before_state=before, clock=clock, sleep=clock.sleep,
        )
        self.assertEqual(res, agy.PromptCheck("fallback", None))
        self.assertEqual(clock.t, 15.0)

        # When herdr_ok is False, missing file must stall (not fallback) at 10.0s
        clock_stall = FakeClock()
        res_stall = agy.confirm_prompt(
            self.run_dir, self.agent, herdr_ok=False, before_state=before,
            clock=clock_stall, sleep=clock_stall.sleep,
        )
        self.assertEqual(res_stall, agy.PromptCheck("stalled", None))
        self.assertEqual(clock_stall.t, 10.0)

    def test_confirm_prompt_upgrades_stall_on_delayed_working_at_6s(self):
        idle = {"agent_state": "idle", "seq": 1}
        working = {"agent_state": "working", "seq": 2}

        with self.subTest(case="delayed_working_at_6s"):
            self.write_state(idle)
            clock = FakeClock(on_sleep=lambda t: self.write_state(working) if t == 6.0 else None)
            res = agy.confirm_prompt(
                self.run_dir, self.agent, herdr_ok=False, before_state=idle, clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.PromptCheck("working", working))
            self.assertEqual(clock.t, 6.0)

        with self.subTest(case="stays_idle_until_10s_grace"):
            self.write_state(idle)
            clock = FakeClock()
            res = agy.confirm_prompt(
                self.run_dir, self.agent, herdr_ok=False, before_state=idle, clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.PromptCheck("stalled", idle))
            self.assertEqual(clock.t, 10.0)

        with self.subTest(case="zero_timeout_returns_immediately"):
            self.write_state(idle)
            clock = FakeClock()
            res = agy.confirm_prompt(
                self.run_dir, self.agent, herdr_ok=False, before_state=idle, timeout_sec=0.0,
                clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.PromptCheck("stalled", idle))
            self.assertEqual(clock.t, 0.0)
            self.assertEqual(clock.sleeps, [])

            self.write_state(working)
            clock_ok = FakeClock()
            res_ok = agy.confirm_prompt(
                self.run_dir, self.agent, herdr_ok=False, before_state=idle, timeout_sec=0.0,
                clock=clock_ok, sleep=clock_ok.sleep,
            )
            self.assertEqual(res_ok, agy.PromptCheck("working", working))
            self.assertEqual(clock_ok.t, 0.0)
            self.assertEqual(clock_ok.sleeps, [])

    def test_confirm_prompt_guards_against_non_positive_poll_sec(self):
        idle = {"agent_state": "idle", "seq": 1}
        self.write_state(idle)
        for bad_poll in (0.0, -0.5):
            with self.subTest(poll_sec=bad_poll):
                clock = FakeClock()
                res = agy.confirm_prompt(
                    self.run_dir, self.agent, herdr_ok=True, before_state=idle,
                    timeout_sec=1.0, poll_sec=bad_poll, clock=clock, sleep=clock.sleep,
                )
                self.assertEqual(res, agy.PromptCheck("stalled", idle))
                self.assertEqual(clock.t, 1.0)
                self.assertTrue(all(s > 0 for s in clock.sleeps))

    def test_confirm_prompt_prior_active_before_state_requires_new_signal_on_herdr_stall(self):
        before = {"agent_state": "working", "seq": 4, "pending_input": 0}

        with self.subTest(case="herdr_stall_mere_seq_tick_stays_stalled"):
            tick = {"agent_state": "working", "seq": 5, "pending_input": 0}
            self.write_state(tick)
            clock = FakeClock()
            res = agy.confirm_prompt(
                self.run_dir, self.agent, herdr_ok=False, before_state=before, clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.PromptCheck("stalled", tick))
            self.assertEqual(clock.t, 10.0)

        with self.subTest(case="herdr_stall_pending_input_increase_is_working"):
            queued = {"agent_state": "working", "seq": 5, "pending_input": 1}
            self.write_state(queued)
            clock = FakeClock()
            res = agy.confirm_prompt(
                self.run_dir, self.agent, herdr_ok=False, before_state=before, clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.PromptCheck("working", queued))
            self.assertEqual(clock.t, 0.0)

        with self.subTest(case="herdr_stall_working_to_idle_to_working_is_working"):
            idle = {"agent_state": "idle", "seq": 5, "pending_input": 0}
            new_turn = {"agent_state": "working", "seq": 6, "pending_input": 0}
            self.write_state(before)

            def step(t: float) -> None:
                if t == 0.5:
                    self.write_state(idle)
                elif t == 1.0:
                    self.write_state(new_turn)

            clock = FakeClock(on_sleep=step)
            res = agy.confirm_prompt(
                self.run_dir, self.agent, herdr_ok=False, before_state=before, clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.PromptCheck("working", new_turn, min_work_seq=5))
            self.assertEqual(clock.t, 1.0)

        with self.subTest(case="herdr_ok_working_seq_tick_still_returns_working"):
            tick = {"agent_state": "working", "seq": 5, "pending_input": 0}
            self.write_state(tick)
            clock = FakeClock()
            res = agy.confirm_prompt(
                self.run_dir, self.agent, herdr_ok=True, before_state=before, clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.PromptCheck("working", tick))
            self.assertEqual(clock.t, 0.0)

    def test_agent_alive_treats_only_agent_not_found_as_exited(self):
        from herdr_review.herdr import HerdrResult

        class StubHerdr:
            def __init__(self, result: HerdrResult):
                self.result = result

            def agent_get(self, name: str) -> HerdrResult:
                return self.result

        self.assertTrue(agy.agent_alive(StubHerdr(HerdrResult(True, 0, result={"agent": {}})), "a"))
        self.assertFalse(agy.agent_alive(StubHerdr(HerdrResult(False, 1, error_code="agent_not_found", message="gone")), "a"))
        self.assertTrue(agy.agent_alive(StubHerdr(HerdrResult(False, 1, error_code="herdr_failed", message="ipc busy")), "a"))
        self.assertTrue(agy.agent_alive(StubHerdr(HerdrResult(False, 124, error_code="timeout", message="timed out")), "a"))

    def test_check_before_retry_covers_all_outcomes_and_flag_clearing(self):
        before_idle = {"agent_state": "idle", "seq": 1}

        # confirm takes precedence even if seq matches before_state
        confirm_same_seq = {"agent_state": "tool_use", "confirm": True, "seq": 1}
        self.assertEqual(
            agy.check_before_retry(confirm_same_seq, before_state=before_idle),
            agy.PreRetryCheck("confirm", confirm_same_seq, False, False),
        )

        # fresh working -> working
        working = {"agent_state": "working", "seq": 2}
        self.assertEqual(
            agy.check_before_retry(working, before_state=before_idle),
            agy.PreRetryCheck("working", working, False, False),
        )

        # fresh error with prior_error=False -> error
        err = {"agent_state": "error", "seq": 2}
        self.assertEqual(
            agy.check_before_retry(err, before_state=before_idle, prior_error=False),
            agy.PreRetryCheck("error", err, False, False),
        )

        # carried-over error with prior_error=True stays idle, clears on fresh idle, then catches fresh error
        before_err = {"agent_state": "error", "seq": 5}
        carried = {"agent_state": "error", "seq": 6}
        self.assertEqual(
            agy.check_before_retry(carried, before_state=before_err, prior_error=True),
            agy.PreRetryCheck("idle", carried, True, False),
        )
        cleared_idle = {"agent_state": "idle", "seq": 7}
        after_clear = agy.check_before_retry(cleared_idle, before_state=before_err, prior_error=True)
        self.assertEqual(after_clear, agy.PreRetryCheck("idle", cleared_idle, False, False))
        fresh_err = {"agent_state": "error", "seq": 8}
        self.assertEqual(
            agy.check_before_retry(fresh_err, before_state=before_err, prior_error=after_clear.prior_error),
            agy.PreRetryCheck("error", fresh_err, False, False),
        )

        # prior_active suppresses mere active seq tick, clears on fresh idle, then catches new working
        before_active = {"agent_state": "working", "seq": 4, "pending_input": 0}
        tick = {"agent_state": "working", "seq": 5, "pending_input": 0}
        self.assertEqual(
            agy.check_before_retry(tick, before_state=before_active, prior_active=True),
            agy.PreRetryCheck("idle", tick, False, True),
        )
        queued = {"agent_state": "working", "seq": 5, "pending_input": 1}
        self.assertEqual(
            agy.check_before_retry(queued, before_state=before_active, prior_active=True),
            agy.PreRetryCheck("working", queued, False, True),
        )
        mid_idle = {"agent_state": "idle", "seq": 6, "pending_input": 0}
        after_idle = agy.check_before_retry(mid_idle, before_state=before_active, prior_active=True)
        self.assertEqual(after_idle, agy.PreRetryCheck("idle", mid_idle, False, False, min_work_seq=6))
        new_work = {"agent_state": "working", "seq": 7, "pending_input": 0}
        self.assertEqual(
            agy.check_before_retry(
                new_work, before_state=before_active, prior_active=after_idle.prior_active,
                min_work_seq=after_idle.min_work_seq,
            ),
            agy.PreRetryCheck("working", new_work, False, False, min_work_seq=6),
        )

        # missing depends on had_sensor
        self.assertEqual(
            agy.check_before_retry(None, before_state=before_idle, had_sensor=True),
            agy.PreRetryCheck("missing", None, False, False),
        )
        self.assertEqual(
            agy.check_before_retry(None, before_state=None, had_sensor=False),
            agy.PreRetryCheck("idle", None, False, False),
        )

        # same idle snapshot -> idle
        self.assertEqual(
            agy.check_before_retry(dict(before_idle), before_state=before_idle, had_sensor=True),
            agy.PreRetryCheck("idle", before_idle, False, False),
        )

    def test_sensor_non_work_states_match_agy_startup_states(self):
        from herdr_review import sensor

        self.assertEqual(sensor._NON_WORK_STATES, frozenset({"", "idle", "error"}) | agy.STARTUP_STATES)

    def test_prompt_status_recognizes_completed_turn_via_last_work_seq(self):
        before = {"agent_state": "idle", "seq": 100, "last_work_seq": 90}
        # Completed turn: idle snapshot carrying last_work_seq > before.seq
        completed = {"agent_state": "idle", "seq": 102, "last_work_seq": 101}
        self.assertEqual(agy.prompt_status(completed, before_state=before), "working")
        # Stale last_work_seq from earlier turn stays idle even on a newer idle refresh
        refreshed_idle = {"agent_state": "idle", "seq": 105, "last_work_seq": 90}
        self.assertEqual(agy.prompt_status(refreshed_idle, before_state=before), "idle")
        # Standalone classification (before_state=None, min_work_seq=None) stays idle for follow-up retry eligibility
        self.assertEqual(agy.prompt_status(completed), "idle")
        # Error and confirm still take precedence over last_work_seq
        errored = {"agent_state": "error", "seq": 102, "last_work_seq": 101}
        self.assertEqual(agy.prompt_status(errored, before_state=before), "error")
        confirming = {"agent_state": "idle", "confirm": True, "seq": 102, "last_work_seq": 101}
        self.assertEqual(agy.prompt_status(confirming, before_state=before), "confirm")
        # Startup state never counts as completed work
        startup = {"agent_state": "initializing", "seq": 102, "last_work_seq": 101}
        self.assertEqual(agy.prompt_status(startup, before_state=before), "idle")

    def test_confirm_prompt_accepts_fast_turn_finished_before_poll(self):
        before = {"agent_state": "idle", "seq": 100}
        completed = {"agent_state": "idle", "seq": 102, "last_work_seq": 101}

        for herdr_ok in (True, False):
            with self.subTest(herdr_ok=herdr_ok):
                self.write_state(completed)
                clock = FakeClock()
                res = agy.confirm_prompt(
                    self.run_dir, self.agent, herdr_ok=herdr_ok, before_state=before,
                    clock=clock, sleep=clock.sleep,
                )
                self.assertEqual(res, agy.PromptCheck("working", completed))
                self.assertEqual(clock.t, 0.0)

        with self.subTest(case="no_before_state_sensor_appears_after_fast_turn"):
            self.write_state({"agent_state": "idle", "seq": 2, "last_work_seq": 1})
            clock = FakeClock()
            res = agy.confirm_prompt(
                self.run_dir, self.agent, herdr_ok=True, before_state=None, clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res.outcome, "working")
            self.assertEqual(clock.t, 0.0)

        with self.subTest(case="error_to_work_to_error_between_polls_clears_prior_error"):
            before_err = {"agent_state": "error", "seq": 5}
            new_err = {"agent_state": "error", "seq": 7, "last_work_seq": 6}
            self.write_state(new_err)
            clock = FakeClock()
            res = agy.confirm_prompt(
                self.run_dir, self.agent, herdr_ok=True, before_state=before_err, clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.PromptCheck("error", new_err))
            self.assertEqual(clock.t, 0.0)

        with self.subTest(case="prior_active_old_turn_finishing_does_not_falsely_confirm_stall"):
            before_active = {"agent_state": "working", "seq": 4, "last_work_seq": 4}
            old_finished = {"agent_state": "idle", "seq": 6, "last_work_seq": 5}
            self.write_state(old_finished)
            clock = FakeClock()
            res = agy.confirm_prompt(
                self.run_dir, self.agent, herdr_ok=False, before_state=before_active,
                clock=clock, sleep=clock.sleep,
            )
            self.assertEqual(res, agy.PromptCheck("stalled", old_finished, min_work_seq=6))
            self.assertEqual(clock.t, 10.0)
            # Passing min_work_seq to check_before_retry also refuses the finished old turn, but accepts a new turn
            self.assertEqual(
                agy.check_before_retry(
                    old_finished, before_state=before_active, prior_active=False, min_work_seq=res.min_work_seq,
                ).outcome,
                "idle",
            )
            new_finished = {"agent_state": "idle", "seq": 8, "last_work_seq": 7}
            self.assertEqual(
                agy.check_before_retry(
                    new_finished, before_state=before_active, prior_active=False, min_work_seq=res.min_work_seq,
                ).outcome,
                "working",
            )


if __name__ == "__main__":
    unittest.main()
