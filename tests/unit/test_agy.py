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


if __name__ == "__main__":
    unittest.main()
