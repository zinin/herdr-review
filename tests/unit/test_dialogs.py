import unittest

from herdr_review.dialogs import ADD_DIR_REFUSAL, AGY_LOGIN_REFUSAL, AGY_TRUST_REFUSAL, MCP_REFUSAL, MCP_UNCHECKED, DialogOutcome, codex_session_ready, codex_update_complete, codex_update_running, codex_update_started, grok_background, mcp_check, recognize, resolve_startup_dialog, screen_changed_materially
from tests.unit.fakeherdr import FakeHerdr

CLAUDE_TRUST_ON_NO = "Quick safety check … ❯ No, exit\n  Yes, I trust this folder\nEnter to confirm · Esc to cancel\n"
CLAUDE_TRUST_ON_YES = "Quick safety check … ❯ Yes, I trust this folder\n  No, exit\n"
# Claude Code 2.1.327 in run hriq9i: a directory given with --add-dir that it has not trusted before.
CLAUDE_ADD_DIR = (
    "───────────────────────────────────────────────────────────────────────────────────────────────────────────\n"
    " Adding a new directory:\n"
    "\n"
    " /home/zinin/.local/state/herdr-review/runs\n"
    "\n"
    " This session hasn't worked here before. Is this a directory you created or one you trust?\n"
    "\n"
    " Claude Code'll be able to read, edit, and execute files here. Its skills, commands, and agents load and\n"
    " can run commands, and so can the git settings of its repository. Your answer holds for this session.\n"
    " Starting Claude Code in this directory and trusting it there lasts, and covers its whole repository or\n"
    " everything below it.\n"
    "\n"
    " Security guide\n"
    "\n"
    " ❯ No, exit\n"
    "   Yes, add it\n"
    "\n"
    " Enter to confirm · Esc to cancel\n"
)
CLAUDE_ADD_DIR_UNARMED = CLAUDE_ADD_DIR.replace(" ❯ No, exit", "   No, exit")     # its first 500 ms: no cursor yet
CLAUDE_ADD_DIR_NARROW = (                                                           # a narrow pane wraps the phrases
    "──────────────────\n"
    " Adding a new\n"
    " directory:\n"
    "\n"
    " /home/u/.local/st\n"
    " ate/herdr-review/\n"
    " runs\n"
    "\n"
    " This session\n"
    " hasn't worked here\n"
    " before. Is this a\n"
    " directory you\n"
    " created or one\n"
    " you trust?\n"
    "\n"
    " ❯ No, exit\n"
    "   Yes, add it\n"
)
# Claude Code 2.1.327 in a pane under 30 rows that the dialog overflows: the title scrolled out of sight, the path
# repeated under the options.
CLAUDE_ADD_DIR_CUT_TOP = (
    " Starting Claude Code in this directory and trusting it there lasts, and covers its whole repository or\n"
    " everything below it.\n"
    " Security guide\n"
    " ❯ No, exit\n"
    "   Yes, add it\n"
    " Enter to confirm · Esc to cancel\n"
    " Adding: /home/zinin/.local/state/herdr-review/runs\n"
)
# Full-screen, the same pane clips the bottom instead: a warning above the dialog, its options out of sight.
CLAUDE_ADD_DIR_CUT_BOTTOM = (
    " Esc to exit · To add it, first make the window taller\n"
    "───────────────────────────────────────────────────────────────────────────────────────────────────────────\n"
    " Adding a new directory:\n"
    " /home/zinin/.local/state/herdr-review/runs\n"
    " This session hasn't worked here before. Is this a directory you created or one you trust?\n"
)
MCP_ONE = (
    "New MCP server found in this project: dummy\n"
    "  Use this MCP server\n  Use this and all future MCP servers in this project\n"
    "❯ Continue without using this MCP server\nEnter to confirm · Esc to cancel\n"
)
MCP_MANY = (
    "2 new MCP servers found in this project\nSelect any you wish to enable.\n"
    "❯ [✔] one\n  [✔] two\n  Enable selected\nSpace to select · Esc to reject all\n"
)
CODEX_TRUST_ON_TRUST = "Trust this folder? Codex can read, edit, and run files here.\n› 1. Trust and continue\n  2. Quit\n  enter continue · esc quit\n"
CODEX_TRUST_ON_QUIT = "Trust this folder? Codex can read, edit, and run files here.\n  1. Trust and continue\n› 2. Quit\n"
GROK_TRUST = "Do you trust the contents of this directory?\n  Yes, proceed   y\n  No, quit   n\n"
AGY_TRUST_SCREEN = (
    "Accessing workspace:\n\n/home/u/app\n\nDo you trust the contents of this project?\n\n"
    "Antigravity CLI requires permission to read, edit, and execute files here.\n\n"
    "> Yes, I trust this folder\n  No, exit\n\n  ↑/↓ Navigate · enter Confirm\n"
)
# Antigravity CLI 1.5.25 in run hre2cx: not signed in.
AGY_LOGIN_METHOD = (
    "Welcome to the Antigravity CLI. You are currently not signed in.\n\n"
    "Select login method:\n"
    "> 1. Google OAuth\n"
    "  2. Use a Google Cloud project\n\n"
    "  ↑/↓ Navigate · enter Select\n"
)
AGY_LOGIN_METHOD_CLIPPED = (
    "Select login method:\n"
    "> 1. Google OAuth\n"
    "  2. Use a Google Cloud project\n\n"
    "  ↑/↓ Navigate · enter Select\n"
)
AGY_LOGIN_OAUTH = (
    "Open the URL below in your browser:\n\n"
    "→ Click here to authenticate\n\n"
    "After authenticating, copy the code displayed in the browser and paste it below:\n\n"
    "authorization code...\n"
)
AGY_LOGIN_OAUTH_NARROW = (
    "\x1b[36m│ Open the URL below in │\n"
    "│ your browser:         │\n"
    "│ After authenticating, │\n"
    "│ copy the code         │\n"
    "│ displayed in the      │\n"
    "│ browser and paste it  │\n"
    "│ below:                │\n"
    "│ authorization         │\n"
    "│ code...               │\x1b[0m\n"
)
CLAUDE_IDLE = "❯ \n  ⏵⏵ auto mode on (shift+tab to cycle)\n"
# Grok 1.0.50 in run hrlwi8: the bottom of the screen, below the transcript.
GROK_INPUT = (
    "  [Click here to Upgrade] or use Ctrl+O\n"
    "\n"
    "  ╭──────────────────────────────────────────────────────╮\n"
    "  │ ❯                                                    │\n"
    "  ╰──────────── DeepSeek-V4.1-Flash (LANIT) (max) · auto-review ─╯\n"
    "\n"
    "  Shift+Tab:mode  │  Ctrl+.:shortcuts\n"
)
GROK_WAIT_SCREEN = (            # the turn waits for its background task in get_command_or_subagent_output
    "     ◆ Ran read the wave's error recording\n"
    "     ◆ Thought for 2.4s\n"
    "\n"
    "    ◉ 1 command still running · send a message to interrupt\n"
    "\n" + GROK_INPUT
)
GROK_QUEUED_SCREEN = (          # a prompt sent meanwhile waits in grok's queue
    "     ◆ Thought for 2.4s\n"
    "\n"
    "    #1 You have not written a valid review to /run/reviews/deepseek.md (file missing). Read /run/prompts/…\n"
    "\n"
    "    ○ 1 command still running · 1 queued, Enter to send now\n"
    "\n" + GROK_INPUT
)
GROK_WORKING_SCREEN = (
    "  ┃  ◆ Thinking…\n"
    "\n"
    "    ⠦ Thinking… 12s                                                       12s ⇣150k [stop]\n"
    "\n" + GROK_INPUT
)
GROK_IDLE_SCREEN = "     ◆ Wrote the review\n\n" + GROK_INPUT
# A narrow pane of the grid layout wraps a dialog's phrase over two lines, inside the dialog's box.
MCP_ONE_NARROW = (
    "╭──────────────────────────────╮\n"
    "│ New MCP server found in this │\n"
    "│ project: dummy               │\n"
    "│   Use this MCP server        │\n"
    "│ ❯ Continue without using     │\n"
    "│   this MCP server            │\n"
    "╰──────────────────────────────╯\n"
)
MCP_MANY_NARROW = (
    "╭─────────────────────────╮\n"
    "│ 2 new MCP servers found │\n"
    "│ in this project         │\n"
    "│ Select any you wish to  │\n"
    "│ enable.                 │\n"
    "│ ❯ [✔] one               │\n"
    "│   [✔] two               │\n"
    "│   Enable selected       │\n"
    "╰─────────────────────────╯\n"
)
GROK_TRUST_NARROW = (
    "╭───────────────────────────╮\n"
    "│ Do you trust the contents │\n"
    "│ of this directory?        │\n"
    "│   Yes, proceed   y        │\n"
    "│   No, quit   n            │\n"
    "╰───────────────────────────╯\n"
)
CLAUDE_TRUST_NARROW_ON_YES = (                          # the wrap leaves the cursor line without its option's words
    "╭──────────────╮\n"
    "│ Quick safety │\n"
    "│ check …      │\n"
    "│ ❯ Yes, I     │\n"
    "│   trust this │\n"
    "│   folder     │\n"
    "│   No, exit   │\n"
    "╰──────────────╯\n"
)


class CodexStartupDetectionTest(unittest.TestCase):
    SCREENS = (
        ("update menu", "Update available · 0.159.2 → 0.160.0\n› 1. Update now (runs installer)\n", (True, False, False, False)),
        ("installer", "Updating Codex via `installer`...\n==> Downloading Codex CLI\n", (True, False, True, False)),
        ("success marker", "🎉 Update ran successfully! Please restart Codex.\n", (False, True, True, False)),
        ("bare restart fragment", "Please restart Codex.\n", (False, False, False, False)),
        ("bare success fragment", "Update ran successfully!\n", (False, False, False, False)),
        ("normal TUI", "╭ OpenAI Codex (v0.160.0) ╮\n› Ask Codex to do anything\n", (False, False, False, True)),
        ("unrelated text", "Updating another tool...\nAn update is available.\n", (False, False, False, False)),
        ("empty screen", "", (False, False, False, False)),
        ("colored wrapped menu", "\x1b[33m│ Update │\n│ available │\n│ › 1. Update │\n│ now │\x1b[0m\n", (True, False, False, False)),
        ("colored wrapped installer", "\x1b[33m│ Updating Codex │\n│ via `installer`... │\x1b[0m\n", (True, False, True, False)),
        ("colored wrapped success", "\x1b[32m│ Update ran │\n│ successfully! │\n│ Please restart │\n│ Codex. │\x1b[0m\n", (False, True, True, False)),
        ("colored wrapped TUI", "\x1b[32m│ OpenAI Codex │\n│ (v0.160.0) │\x1b[0m\n› Ask Codex to do anything\n", (False, False, False, True)),
        ("TUI with update menu", "OpenAI Codex (v0.160.0)\nUpdate available\nUpdate now\n", (True, False, False, False)),
        ("TUI with installer", "OpenAI Codex (v0.160.0)\nUpdating Codex via `installer`...\n", (True, False, True, False)),
        ("TUI with success marker", "OpenAI Codex (v0.160.0)\nUpdate ran successfully! Please restart Codex.\n", (False, True, True, False)),
        ("TUI with bare restart fragment", "OpenAI Codex (v0.160.0)\nPlease restart Codex.\n", (False, False, False, True)),
    )

    def test_codex_update_started_requires_a_menu_or_installer_output(self):
        for label, screen, expected in self.SCREENS:
            with self.subTest(screen=label):
                self.assertIs(codex_update_started(screen), expected[0])

    def test_codex_update_complete_requires_the_full_success_marker(self):
        for label, screen, expected in self.SCREENS:
            with self.subTest(screen=label):
                self.assertIs(codex_update_complete(screen), expected[1])

    def test_codex_update_running_includes_the_success_marker(self):
        for label, screen, expected in self.SCREENS:
            with self.subTest(screen=label):
                self.assertIs(codex_update_running(screen), expected[2])

    def test_codex_session_ready_excludes_recognized_update_output(self):
        for label, screen, expected in self.SCREENS:
            with self.subTest(screen=label):
                self.assertIs(codex_session_ready(screen), expected[3])


class StartupDialogTest(unittest.TestCase):
    def test_trust_dialog_is_confirmed(self):
        h = FakeHerdr()
        h.screens["hr1-orch"] = CLAUDE_TRUST_ON_NO
        self.assertEqual(resolve_startup_dialog(h, "hr1-orch"), DialogOutcome(resolved=True))
        self.assertIn(("agent_send_keys", "hr1-orch", ("down", "enter")), h.calls)
        self.assertIn(("agent_wait", "hr1-orch", "idle", 30000), h.calls)

    def test_cursor_on_yes_sends_enter_only(self):
        h = FakeHerdr()
        h.screens["hr1-orch"] = CLAUDE_TRUST_ON_YES
        self.assertTrue(resolve_startup_dialog(h, "hr1-orch").resolved)
        self.assertEqual(h.calls_named("agent_send_keys"), [("agent_send_keys", "hr1-orch", ("enter",))])

    def test_unknown_dialog_is_left_alone(self):
        h = FakeHerdr()
        h.screens["hr1-orch"] = "Please log in to continue\n"
        self.assertEqual(resolve_startup_dialog(h, "hr1-orch"), DialogOutcome(resolved=False))
        self.assertEqual(h.calls_named("agent_send_keys"), [])

    def test_trust_dialog_without_cursor_is_left_to_orchestrator(self):
        h = FakeHerdr()
        h.screens["hr1-orch"] = "Yes, I trust this folder\nNo, exit\n"
        self.assertFalse(resolve_startup_dialog(h, "hr1-orch").resolved)
        self.assertEqual(h.calls_named("agent_send_keys"), [])

    def test_the_same_dialog_after_a_timed_out_wait_gets_no_second_key(self):
        h = FakeHerdr()
        h.wait_ok = False
        h.screens["hr1-orch"] = CLAUDE_TRUST_ON_YES
        self.assertEqual(resolve_startup_dialog(h, "hr1-orch"), DialogOutcome(resolved=False))
        self.assertEqual(len(h.calls_named("agent_send_keys")), 1)       # its text lingers or it is stuck: never a second key

    def test_the_mcp_dialog_after_a_timed_out_wait_is_refused(self):
        h = FakeHerdr()
        h.wait_results["hr1-rv"] = [False]                  # the wait after the trust answer times out
        h.screens["hr1-rv"] = CLAUDE_TRUST_ON_YES
        h.screens_after_wait["hr1-rv"] = [MCP_ONE]
        self.assertEqual(resolve_startup_dialog(h, "hr1-rv"), DialogOutcome(resolved=False, refusal=MCP_REFUSAL))
        self.assertEqual(len(h.calls_named("agent_send_keys")), 1)

    def test_an_agent_slow_to_turn_idle_after_the_answer_is_resolved(self):
        h = FakeHerdr()
        h.wait_results["hr1-orch"] = [False, True]           # the dialog is gone, but idle comes after the first wait
        h.screens["hr1-orch"] = CLAUDE_TRUST_ON_YES
        h.screens_after_wait["hr1-orch"] = [CLAUDE_IDLE]
        self.assertEqual(resolve_startup_dialog(h, "hr1-orch"), DialogOutcome(resolved=True))
        self.assertEqual(len(h.calls_named("agent_send_keys")), 1)
        self.assertEqual(len(h.calls_named("agent_wait")), 2)

    def test_an_agent_that_never_turns_idle_after_the_answer_is_not_resolved(self):
        h = FakeHerdr()
        h.wait_results["hr1-orch"] = [False, False]
        h.screens["hr1-orch"] = CLAUDE_TRUST_ON_YES
        h.screens_after_wait["hr1-orch"] = [CLAUDE_IDLE]
        self.assertEqual(resolve_startup_dialog(h, "hr1-orch"), DialogOutcome(resolved=False))
        self.assertEqual(len(h.calls_named("agent_send_keys")), 1)
        self.assertEqual(len(h.calls_named("agent_wait")), 2)

    def test_the_same_dialog_after_a_failed_or_blank_read_gets_no_second_key(self):
        for gap in (None, ""):                              # a read that failed, a blank screen
            with self.subTest(gap=gap):
                h = FakeHerdr()
                h.wait_ok = False                           # the dialog holds the agent: every wait times out
                h.screens["hr1-grok"] = GROK_TRUST
                h.reads["hr1-grok"] = [GROK_TRUST, gap]     # the first look, then the look after the wait
                self.assertEqual(resolve_startup_dialog(h, "hr1-grok"), DialogOutcome(resolved=False))
                self.assertEqual(h.calls_named("agent_send_keys"), [("agent_send_keys", "hr1-grok", ("y",))])

    def test_a_failed_read_after_an_idle_wait_is_not_a_checked_screen(self):
        for waits, reads in (
            ([True], [CLAUDE_TRUST_ON_YES, None]),                        # idle, then the look fails
            ([False, True], [CLAUDE_TRUST_ON_YES, CLAUDE_IDLE, None]),    # a clean look; the extra wait sees idle, its look fails
        ):
            with self.subTest(waits=waits):
                h = FakeHerdr()
                h.wait_results["hr1-orch"] = list(waits)
                h.reads["hr1-orch"] = list(reads)
                self.assertEqual(resolve_startup_dialog(h, "hr1-orch"), DialogOutcome(resolved=False))
                self.assertEqual(h.calls_named("agent_send_keys"), [("agent_send_keys", "hr1-orch", ("enter",))])

    def test_after_the_extra_wait_only_its_own_look_counts(self):
        h = FakeHerdr()
        h.wait_results["hr1-orch"] = [False, True]
        h.reads["hr1-orch"] = [CLAUDE_TRUST_ON_YES, None, CLAUDE_IDLE]    # the look after the timed-out wait fails, the extra one reads
        self.assertEqual(resolve_startup_dialog(h, "hr1-orch"), DialogOutcome(resolved=True))
        self.assertEqual(h.calls_named("agent_send_keys"), [("agent_send_keys", "hr1-orch", ("enter",))])
        self.assertEqual(len(h.calls_named("agent_read")), 3)

    def test_an_mcp_dialog_after_the_extra_wait_is_refused(self):
        h = FakeHerdr()
        h.wait_results["hr1-rv"] = [False, True]            # the answer's wait times out; the extra one sees idle
        h.screens["hr1-rv"] = CLAUDE_TRUST_ON_NO
        h.screens_after_wait["hr1-rv"] = [CLAUDE_IDLE, MCP_MANY]   # the dialog herdr calls idle, up after the extra wait
        self.assertEqual(resolve_startup_dialog(h, "hr1-rv"), DialogOutcome(resolved=False, refusal=MCP_REFUSAL))
        self.assertEqual(h.calls_named("agent_send_keys"), [("agent_send_keys", "hr1-rv", ("down", "enter"))])

    def test_a_failed_wait_other_than_a_timeout_sends_no_second_key(self):
        h = FakeHerdr()
        h.wait_ok = False
        h.wait_error = ("server_error", "boom")
        h.screens["hr1-orch"] = CLAUDE_TRUST_ON_YES
        self.assertEqual(resolve_startup_dialog(h, "hr1-orch"), DialogOutcome(resolved=False))
        self.assertEqual(len(h.calls_named("agent_send_keys")), 1)

    def test_dialog_still_on_screen_after_wait_is_not_resolved(self):
        h = FakeHerdr()
        h.keep_screen_on_wait = True
        h.screens["hr1-orch"] = CLAUDE_TRUST_ON_NO
        self.assertFalse(resolve_startup_dialog(h, "hr1-orch").resolved)
        self.assertEqual(len(h.calls_named("agent_send_keys")), 1)       # idle, yet the same dialog: never a second key

    def test_mcp_dialog_is_refused_without_a_key(self):
        for screen in (MCP_ONE, MCP_MANY):
            with self.subTest(screen=screen.splitlines()[0]):
                h = FakeHerdr()
                h.screens["hr1-rv"] = screen
                self.assertEqual(resolve_startup_dialog(h, "hr1-rv"), DialogOutcome(resolved=False, refusal=MCP_REFUSAL))
                self.assertEqual(h.calls_named("agent_send_keys"), [])

    def test_mcp_dialog_after_the_trust_dialog_is_refused(self):
        h = FakeHerdr()
        h.wait_ok = False                                   # an agent held by a dialog never turns idle
        h.screens["hr1-rv"] = CLAUDE_TRUST_ON_NO
        h.screens_after_wait["hr1-rv"] = [MCP_MANY]
        self.assertEqual(resolve_startup_dialog(h, "hr1-rv").refusal, MCP_REFUSAL)
        self.assertEqual(h.calls_named("agent_send_keys"), [("agent_send_keys", "hr1-rv", ("down", "enter"))])

    def test_mcp_dialog_after_an_idle_wait_is_refused(self):
        h = FakeHerdr()
        h.screens["hr1-rv"] = CLAUDE_TRUST_ON_NO
        h.screens_after_wait["hr1-rv"] = [MCP_ONE]
        self.assertEqual(resolve_startup_dialog(h, "hr1-rv"), DialogOutcome(resolved=False, refusal=MCP_REFUSAL))
        self.assertEqual(h.calls_named("agent_send_keys"), [("agent_send_keys", "hr1-rv", ("down", "enter"))])

    def test_codex_trust_dialog(self):
        for screen, keys in ((CODEX_TRUST_ON_TRUST, ("enter",)), (CODEX_TRUST_ON_QUIT, ("up", "enter"))):
            with self.subTest(keys=keys):
                h = FakeHerdr()
                h.screens["hr1-codex"] = screen
                self.assertTrue(resolve_startup_dialog(h, "hr1-codex").resolved)
                self.assertEqual(h.calls_named("agent_send_keys"), [("agent_send_keys", "hr1-codex", keys)])

    def test_grok_trust_dialog(self):
        h = FakeHerdr()
        h.screens["hr1-grok"] = GROK_TRUST
        self.assertTrue(resolve_startup_dialog(h, "hr1-grok").resolved)
        self.assertEqual(h.calls_named("agent_send_keys"), [("agent_send_keys", "hr1-grok", ("y",))])

    def test_a_dialog_a_narrow_pane_wraps_is_refused_or_answered_as_usual(self):
        h = FakeHerdr()
        h.screens["hr1-rv"] = MCP_ONE_NARROW
        self.assertEqual(resolve_startup_dialog(h, "hr1-rv"), DialogOutcome(resolved=False, refusal=MCP_REFUSAL))
        self.assertEqual(h.calls_named("agent_send_keys"), [])
        h.screens["hr1-grok"] = GROK_TRUST_NARROW
        self.assertTrue(resolve_startup_dialog(h, "hr1-grok").resolved)
        self.assertEqual(h.calls_named("agent_send_keys"), [("agent_send_keys", "hr1-grok", ("y",))])

    def test_a_cursor_line_the_wrap_left_without_its_option_gets_no_key(self):
        h = FakeHerdr()
        h.screens["hr1-orch"] = CLAUDE_TRUST_NARROW_ON_YES
        self.assertEqual(resolve_startup_dialog(h, "hr1-orch"), DialogOutcome(resolved=False))   # blocked-start, as for any unknown layout
        self.assertEqual(h.calls_named("agent_send_keys"), [])

    def test_the_dialog_for_a_new_directory_is_refused_without_a_key(self):
        for label, screen in (
            ("wide", CLAUDE_ADD_DIR), ("unarmed", CLAUDE_ADD_DIR_UNARMED), ("narrow", CLAUDE_ADD_DIR_NARROW),
            ("cut top", CLAUDE_ADD_DIR_CUT_TOP), ("cut bottom", CLAUDE_ADD_DIR_CUT_BOTTOM),
        ):
            with self.subTest(screen=label):
                h = FakeHerdr()
                h.screens["hr1-orch"] = screen
                self.assertEqual(resolve_startup_dialog(h, "hr1-orch"), DialogOutcome(resolved=False, refusal=ADD_DIR_REFUSAL))
                self.assertEqual(h.calls_named("agent_send_keys"), [])

    def test_the_dialog_for_a_new_directory_after_the_trust_dialog_is_refused(self):
        h = FakeHerdr()
        h.wait_ok = False                                   # an agent held by a dialog never turns idle
        h.screens["hr1-rv"] = CLAUDE_TRUST_ON_NO            # Claude Code asks about the repository first
        h.screens_after_wait["hr1-rv"] = [CLAUDE_ADD_DIR]
        self.assertEqual(resolve_startup_dialog(h, "hr1-rv"), DialogOutcome(resolved=False, refusal=ADD_DIR_REFUSAL))
        self.assertEqual(h.calls_named("agent_send_keys"), [("agent_send_keys", "hr1-rv", ("down", "enter"))])


class MCPCheckTest(unittest.TestCase):
    def test_the_screen_after_a_start_is_read_once_more_and_never_passed_unread(self):
        for reads, outcome in (
            ([CLAUDE_IDLE], DialogOutcome(resolved=True)),
            ([""], DialogOutcome(resolved=True)),                             # blank, but read: only a failed read is no look
            ([MCP_MANY], DialogOutcome(resolved=False, refusal=MCP_REFUSAL)),
            ([None, CLAUDE_IDLE], DialogOutcome(resolved=True)),              # one failed read is read again
            ([None, MCP_ONE], DialogOutcome(resolved=False, refusal=MCP_REFUSAL)),
            ([None, None], DialogOutcome(resolved=False)),                    # nothing was checked: neither resolved nor refused
        ):
            with self.subTest(reads=reads):
                h = FakeHerdr()
                h.reads["hr1-rv"] = list(reads)
                self.assertEqual(mcp_check(h, "hr1-rv"), outcome)
                self.assertEqual(len(h.calls_named("agent_read")), len(reads))
                self.assertEqual(h.calls_named("agent_send_keys"), [])

    def test_an_mcp_dialog_a_narrow_pane_wraps_is_refused(self):
        h = FakeHerdr()
        h.screens["hr1-rv"] = MCP_MANY_NARROW
        self.assertEqual(mcp_check(h, "hr1-rv"), DialogOutcome(resolved=False, refusal=MCP_REFUSAL))

    def test_the_dialog_for_a_new_directory_after_a_start_is_refused(self):
        for label, screen in (("wide", CLAUDE_ADD_DIR), ("cut top", CLAUDE_ADD_DIR_CUT_TOP), ("cut bottom", CLAUDE_ADD_DIR_CUT_BOTTOM)):
            with self.subTest(screen=label):
                h = FakeHerdr()
                h.screens["hr1-rv"] = screen
                self.assertEqual(mcp_check(h, "hr1-rv"), DialogOutcome(resolved=False, refusal=ADD_DIR_REFUSAL))
                self.assertEqual(h.calls_named("agent_send_keys"), [])


class RecognizeTest(unittest.TestCase):
    def test_known_dialogs(self):
        self.assertEqual(recognize(MCP_ONE), ("claude-mcp", None))
        self.assertEqual(recognize(MCP_MANY), ("claude-mcp", None))
        self.assertEqual(recognize(CLAUDE_TRUST_ON_NO), ("claude-trust", ("down", "enter")))
        self.assertEqual(recognize(CODEX_TRUST_ON_TRUST), ("codex-trust", ("enter",)))
        self.assertEqual(recognize(GROK_TRUST), ("grok-trust", ("y",)))
        self.assertEqual(recognize(CLAUDE_TRUST_ON_NO + MCP_ONE), ("claude-mcp", None))

    def test_a_phrase_a_narrow_pane_wraps_inside_the_box(self):
        self.assertEqual(recognize(MCP_ONE_NARROW), ("claude-mcp", None))
        self.assertEqual(recognize(MCP_MANY_NARROW), ("claude-mcp", None))
        self.assertEqual(recognize(GROK_TRUST_NARROW), ("grok-trust", ("y",)))
        self.assertEqual(recognize(CLAUDE_TRUST_NARROW_ON_YES), ("claude-trust", None))   # the cursor is read from the raw lines

    def test_the_dialog_for_a_new_directory_is_not_the_trust_dialog(self):
        # "… or one you trust?" is no "Yes, I trust this folder": the runner never answers it
        for label, screen in (
            ("wide", CLAUDE_ADD_DIR), ("unarmed", CLAUDE_ADD_DIR_UNARMED), ("narrow", CLAUDE_ADD_DIR_NARROW),
            ("cut top", CLAUDE_ADD_DIR_CUT_TOP), ("cut bottom", CLAUDE_ADD_DIR_CUT_BOTTOM),
        ):
            with self.subTest(screen=label):
                self.assertEqual(recognize(screen), ("claude-add-dir", None))

    def test_a_cursor_glyph_on_an_unrelated_line_above_the_options(self):
        self.assertEqual(recognize("› Ask Codex to do anything\n" + CODEX_TRUST_ON_QUIT), ("codex-trust", ("up", "enter")))
        self.assertEqual(recognize("❯ ~/src/app\n" + CLAUDE_TRUST_ON_NO), ("claude-trust", ("down", "enter")))

    def test_an_idle_agent_is_not_a_dialog(self):
        self.assertIsNone(recognize("❯ \n  ⏵⏵ auto mode on (shift+tab to cycle)\n"))
        self.assertIsNone(recognize("› Ask Codex to do anything\n"))


class GrokBackgroundTest(unittest.TestCase):
    def test_the_line_of_a_wait_and_of_a_queued_prompt(self):
        self.assertEqual(grok_background(GROK_WAIT_SCREEN), "1 command still running")
        self.assertEqual(grok_background(GROK_QUEUED_SCREEN), "1 command still running")

    def test_the_documented_forms(self):
        self.assertEqual(grok_background("◎ 1 command · 2 monitors · 1 loop · 1 subagent still running\n" + GROK_INPUT),
                         "1 command · 2 monitors · 1 loop · 1 subagent still running")
        self.assertEqual(grok_background("◎ 2 commands still running\n" + GROK_INPUT), "2 commands still running")
        self.assertEqual(grok_background("◎ waiting · send a message to interrupt\n" + GROK_INPUT),
                         "waiting · send a message to interrupt")

    def test_a_line_a_narrow_pane_wrapped(self):
        screen = "  ◉ 1 command still\n  running · send a\n  message to interrupt\n" + GROK_INPUT
        self.assertEqual(grok_background(screen), "1 command still running")

    def test_escapes_and_another_glyph_around_the_line(self):   # Review Focus 4
        screen = "    \x1b[2m●\x1b[0m \x1b[33m1 command\x1b[0m still running · send a message to interrupt\n" + GROK_INPUT
        self.assertEqual(grok_background(screen), "1 command still running")

    def test_no_background_work(self):
        for screen in (GROK_IDLE_SCREEN, GROK_WORKING_SCREEN, CLAUDE_IDLE, ""):
            with self.subTest(screen=screen):
                self.assertIsNone(grok_background(screen))
        transcript = ("     ◆ Task completed in 2m13s: Run gofmt, vet and race tests\n"
                      "     The command is still running in the background. You can continue with other tasks.\n")
        self.assertIsNone(grok_background(transcript + GROK_INPUT))

    def test_only_the_bottom_of_the_screen_counts(self):
        screen = "    ◉ 1 command still running\n" + "     ◆ Ran a command\n" * 25 + GROK_INPUT
        self.assertIsNone(grok_background(screen))

    def test_the_agents_own_words_are_not_the_status_line(self):
        # The transcript's last lines sit within the bottom 20 too; only a line that starts with the status glyph counts.
        for said in ("     1 command still running, so I wait for it.\n",
                     "     Status: 2 commands still running\n",
                     "     ◆ Ran check that 1 command still running\n",
                     "     waiting · send a message to interrupt\n"):
            with self.subTest(said=said):
                self.assertIsNone(grok_background("     ◆ Thought for 2.4s\n" + said + "\n" + GROK_INPUT))

    def test_a_glyph_alone_on_its_line_is_not_the_status_line(self):
        # The status line's words begin on the glyph's own line: the agent's words below a bare glyph do not count.
        self.assertIsNone(grok_background("    ◉\n     1 command still running\n\n" + GROK_INPUT))

    def test_the_bottom_most_status_line_wins_over_a_transcript_line_above_it(self):
        screen = ("    ● 2 commands still running\n"
                  "     ◆ Thought for 2.4s\n"
                  "\n"
                  "    ○ 1 command still running · 1 queued, Enter to send now\n"
                  "\n" + GROK_INPUT)
        self.assertEqual(grok_background(screen), "1 command still running")


class AgyTrustTest(unittest.TestCase):
    def test_agys_trust_dialog_is_agys_and_gets_no_key(self):
        self.assertEqual(recognize(AGY_TRUST_SCREEN), ("agy-trust", None))
        herdr = FakeHerdr()
        herdr.screens["a"] = AGY_TRUST_SCREEN
        out = resolve_startup_dialog(herdr, "a")
        self.assertEqual((out.resolved, out.refusal), (False, AGY_TRUST_REFUSAL))
        self.assertEqual(herdr.calls_named("agent_send_keys"), [])

    def test_the_unchecked_screen_reason_covers_agy_too(self):
        herdr = FakeHerdr()
        herdr.reads["a"] = [None, None]
        self.assertFalse(mcp_check(herdr, "a").resolved)
        self.assertIn("agy", MCP_UNCHECKED)

    def test_agys_trust_dialog_after_a_start_herdr_called_ready_is_refused_too(self):
        herdr = FakeHerdr()
        herdr.screens["a"] = AGY_TRUST_SCREEN
        self.assertEqual(mcp_check(herdr, "a").refusal, AGY_TRUST_REFUSAL)
        self.assertIn("settings.json", AGY_TRUST_REFUSAL)


class AgyLoginAndScopingTest(unittest.TestCase):
    def test_agys_login_screens_are_recognized_and_refused_without_keys(self):
        for label, screen in (
            ("login method", AGY_LOGIN_METHOD),
            ("login method clipped", AGY_LOGIN_METHOD_CLIPPED),
            ("oauth", AGY_LOGIN_OAUTH),
            ("oauth narrow ansi", AGY_LOGIN_OAUTH_NARROW),
        ):
            with self.subTest(screen=label):
                self.assertEqual(recognize(screen), ("agy-login", None))
                self.assertEqual(recognize(screen, kind="agy"), ("agy-login", None))
                for fn in (mcp_check, resolve_startup_dialog):
                    herdr = FakeHerdr()
                    herdr.screens["a"] = screen
                    out = fn(herdr, "a", kind="agy")
                    self.assertEqual(out, DialogOutcome(resolved=False, refusal=AGY_LOGIN_REFUSAL))
                    self.assertEqual(herdr.calls_named("agent_send_keys"), [])
        self.assertIn("login", MCP_UNCHECKED)

    def test_dialog_outcome_records_screen_without_affecting_equality(self):
        herdr = FakeHerdr()
        herdr.screens["a"] = CLAUDE_IDLE
        checked = mcp_check(herdr, "a", kind="claude")
        self.assertEqual(checked, DialogOutcome(resolved=True))
        self.assertEqual(checked.screen, CLAUDE_IDLE)

        herdr2 = FakeHerdr()
        herdr2.screens["a"] = CLAUDE_TRUST_ON_NO
        herdr2.screens_after_wait["a"] = [CLAUDE_IDLE]
        resolved = resolve_startup_dialog(herdr2, "a", kind="claude")
        self.assertEqual(resolved, DialogOutcome(resolved=True))
        self.assertEqual(resolved.screen, CLAUDE_IDLE)

    def test_kind_scoping_ignores_foreign_cli_dialogs(self):
        self.assertIsNone(recognize(AGY_LOGIN_METHOD, kind="claude"))
        self.assertIsNone(recognize(AGY_LOGIN_OAUTH, kind="codex"))
        self.assertIsNone(recognize(AGY_TRUST_SCREEN, kind="codex"))
        self.assertIsNone(recognize(AGY_TRUST_SCREEN, kind="opencode"))
        self.assertIsNone(recognize(CLAUDE_TRUST_ON_NO, kind="agy"))
        self.assertIsNone(recognize(MCP_MANY, kind="agy"))
        self.assertIsNone(recognize(CLAUDE_ADD_DIR, kind="codex"))
        self.assertIsNone(recognize("› 1. Trust and continue\n  2. Quit\n", kind="claude"))
        self.assertIsNone(recognize("Do you trust the contents of this directory?\n", kind="agy"))

        herdr = FakeHerdr()
        herdr.screens["a"] = MCP_MANY
        self.assertEqual(mcp_check(herdr, "a", kind="codex"), DialogOutcome(resolved=True))

    def test_codex_outcome_flags_are_gated_by_kind(self):
        screens = (
            "Update available · 0.159.2 → 0.160.0\n› 1. Update now (runs installer)\n",
            "Updating Codex via `installer`...\n",
            "OpenAI Codex (v0.160.0)\n› Ask Codex to do anything\n",
        )
        for screen in screens:
            with self.subTest(screen=screen.splitlines()[0]):
                for foreign in ("agy", "claude", "grok"):
                    h = FakeHerdr()
                    h.screens["a"] = screen
                    out = mcp_check(h, "a", kind=foreign)
                    self.assertEqual((out.codex_update, out.codex_updating, out.codex_ready), (False, False, False))
                    out2 = resolve_startup_dialog(h, "a", kind=foreign)
                    self.assertEqual((out2.codex_update, out2.codex_updating, out2.codex_ready), (False, False, False))
                h_codex = FakeHerdr()
                h_codex.screens["a"] = screen
                out_codex = mcp_check(h_codex, "a", kind="codex")
                out_none = mcp_check(h_codex, "a")
                self.assertEqual(out_codex, out_none)
                self.assertTrue(out_codex.codex_update or out_codex.codex_updating or out_codex.codex_ready)


class ScreenChangedMateriallyTest(unittest.TestCase):
    def test_minor_or_blank_startup_updates_are_not_material(self):
        agy_before = (
            "Antigravity CLI 1.5.25\n"
            "user@example.com · Pro · gemini-4-neon-high\n"
            "/opt/github/zinin/kintrail\n"
            "────────────────────────────────\n"
            ">\n"
            "────────────────────────────────\n"
            "~/kintrail (main) | gemini-4-neon-high | 100%\n"
        )
        agy_after_auto = (
            "Antigravity CLI 1.5.25\n"
            "user@example.com · Pro · gemini-4-neon-high\n"
            "/opt/github/zinin/kintrail\n"
            "────────────────────────────────\n"
            "> Auto mode: on\n"
            "────────────────────────────────\n"
            "~/kintrail (main) | gemini-4-neon-high | • auto | 100%\n"
        )
        self.assertFalse(screen_changed_materially("idle\n", "idle\n"))
        self.assertFalse(screen_changed_materially("\x1b[32midle\x1b[0m\n", "idle\n"))
        self.assertFalse(screen_changed_materially(agy_before, agy_after_auto))
        self.assertFalse(screen_changed_materially(
            "Claude Code v2.1\n/repo\n>\n10:00\n",
            "Claude Code v2.1\n/repo\n>\n10:01\n",
        ))
        self.assertFalse(screen_changed_materially("", agy_before))

    def test_screen_replacement_new_modal_or_clear_is_material(self):
        banner = (
            "Antigravity CLI 1.5.25\n"
            "user@example.com · Pro\n"
            "/opt/github/zinin/kintrail\n"
            ">\n"
            "status bar\n"
        )
        modal = (
            banner
            + "Unknown modal title\n"
            + "> 1. Confirm\n"
            + "  2. Cancel\n"
        )
        self.assertTrue(screen_changed_materially(AGY_LOGIN_METHOD, AGY_LOGIN_OAUTH))
        self.assertTrue(screen_changed_materially(banner, modal))
        self.assertTrue(screen_changed_materially("idle\n", "other\n"))
        self.assertTrue(screen_changed_materially(banner, ""))

if __name__ == "__main__":
    unittest.main()
