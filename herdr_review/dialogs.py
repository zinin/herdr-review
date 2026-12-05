"""Agent screens the runner reads without an LLM: the startup dialogs it answers, the ones it never answers,
Codex's startup update and grok's background work."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# Claude Code asks at startup to approve the servers of a project's .mcp.json, and saves every answer —
# Esc included — into .claude/settings.local.json of that repository. kinds.claude_session_settings, given
# on the command line, makes the dialog unnecessary.
MCP_DIALOG = re.compile(r"new MCP servers? found in this project", re.IGNORECASE)
MCP_REFUSAL = (
    "Claude Code asks to approve this project's MCP servers (.mcp.json); herdr-review never answers "
    "that dialog: every answer, Esc included, is saved into .claude/settings.local.json of the "
    "repository. Usually the profile passes its own --settings, which replaces the session-only one: "
    'add "enableAllProjectMcpServers": true there.'
)
# Claude Code 2.1.326+ asks at startup about each directory given with --add-dir that it has not trusted before:
# "Adding a new directory: <path>" over "❯ No, exit" / "Yes, add it". A yes loads the directory's skills, commands
# and agents and its repository's git settings into the session: the user's call, not the runner's. Claude Code
# also takes no key typed ahead of the dialog: its options arm 500 ms after it opens, the cursor shows only then.
# A pane under 30 rows that the dialog overflows shows it cut off: its title out of sight above "❯ No, exit" /
# "Yes, add it" and " Adding: <path>" under them, or, full-screen, "To add it, first make the window taller" over a
# title whose options are clipped; so either phrase alone identifies it.
# The session settings of kinds.claude_session_settings grant the runs directory without the dialog.
ADD_DIR_DIALOG = re.compile(r"adding a new directory:|\byes,\s*add it\b", re.IGNORECASE)
ADD_DIR_REFUSAL = (
    "Claude Code asks whether to trust a directory passed with --add-dir; herdr-review never answers that dialog. "
    "For settings.runs_dir drop the flag: herdr-review grants that directory in the --settings it gives a claude "
    'agent, and a profile with its own --settings grants it there with "permissions": {"additionalDirectories": '
    '["<runs_dir>"]}. For another directory start `claude` in it once and accept the trust prompt.'
)
# After a successful start nobody has seen a screen herdr could not read: a prompt typed there could answer
# a dialog the runner never answers (REFUSALS), so none is sent.
MCP_UNCHECKED = (
    "herdr could not read the screen to check for a dialog that is never answered (Claude Code's MCP approval or "
    "its dialog for a directory passed with --add-dir, agy's trust or login screen); no prompt was sent"
)
# agy: "Do you trust the contents of this project?" — the run's session settings trust the repository (agy.py), so
# the dialog means they did not apply. agy saves the answer into the user's settings.json: the runner never gives it.
AGY_TRUST = re.compile(r"do you trust the contents of this project", re.IGNORECASE)
AGY_TRUST_REFUSAL = (
    "agy asks to trust this folder although the run's session settings trust it; herdr-review does not answer, "
    "since agy saves the answer into ~/.gemini/antigravity-cli/settings.json. Check the agy version, or trust the "
    "folder once by hand (run agy there)."
)
# agy: not signed in — shows a login-method picker ("Welcome to the Antigravity CLI. You are currently not signed in."
# over "Select login method: > 1. Google OAuth") or the OAuth code prompt ("Open the URL below in your browser: …
# After authenticating, copy the code displayed in the browser and paste it below: authorization code..."). herdr
# reports the pane idle, so typing a prompt selects Google OAuth and then pastes into the auth-code input.
AGY_LOGIN = re.compile(
    r"welcome to the antigravity cli\.\s*you are currently not signed in"
    r"|select login method:.*google oauth"
    r"|after authenticating,\s*copy the code displayed in the browser"
    r"|open the url below in your browser:.*authorization code\.\.\.",
    re.IGNORECASE,
)
AGY_LOGIN_REFUSAL = (
    "agy is not signed in and shows its login screen; herdr-review never answers login prompts. "
    "Sign in once by hand (run `agy` in a terminal) and retry."
)
# The dialogs the runner recognises and never answers.
REFUSALS = {
    "claude-mcp": MCP_REFUSAL,
    "claude-add-dir": ADD_DIR_REFUSAL,
    "agy-trust": AGY_TRUST_REFUSAL,
    "agy-login": AGY_LOGIN_REFUSAL,
}
# Claude Code: "❯ No, exit" / "Yes, I trust this folder" — the cursor starts on "No, exit".
CLAUDE_CURSOR = "❯"
CLAUDE_TRUST = re.compile(r"yes,\s*i trust", re.IGNORECASE)
CLAUDE_NO = re.compile(r"no,\s*exit", re.IGNORECASE)
# Codex: "› 1. Trust and continue" / "2. Quit".
CODEX_CURSOR = "›"
CODEX_TRUST = re.compile(r"trust and continue", re.IGNORECASE)
CODEX_NO = re.compile(r"\bquit\b", re.IGNORECASE)
# Grok: "Do you trust the contents of this directory?" — the key next to "Yes, proceed" is y.
GROK_TRUST = re.compile(r"do you trust the contents of this directory", re.IGNORECASE)
# A narrow pane of the grid layout wraps a dialog's phrase over two lines, inside the dialog's box.
BOX_DRAWING = re.compile("[\u2500-\u257f]")
WHITESPACE = re.compile(r"\s+")
ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
CODEX_UPDATE_MENU = re.compile(r"\bUpdate available\b.*\bUpdate now\b")
CODEX_UPDATING = re.compile(r"\bUpdating Codex via\b")
CODEX_UPDATED = re.compile(r"\bUpdate ran successfully!\s*Please restart Codex\.")
CODEX_SESSION = re.compile(r"\bOpenAI Codex\s*\(v\d")
# Grok: the status line above its input while background work runs and the agent looks idle — between turns, or
# while a turn waits in get_command_or_subagent_output: "◉ 1 command still running · send a message to interrupt",
# "○ 1 command still running · 1 queued, Enter to send now", "◎ 1 command · 2 monitors · 1 loop · 1 subagent still
# running", "◎ waiting · send a message to interrupt". The circle in front changes with the state; only a line that
# starts with one counts, at the bottom of the screen, where grok draws the line: the transcript just above it may
# hold the same words, the agent's own or a tool's ("… still running in the background"). Of such lines the
# bottom-most one counts, nearest grok's input, and its words must begin on the circle's own line: a narrow pane
# wraps only the rest of the phrase, over at most GROK_STATUS_WRAP more lines.
GROK_STATUS_LINES = 20
GROK_STATUS_WRAP = 3
GROK_STATUS_GLYPHS = "○◌◍◎●◉◐◑◒◓◔◕◯"
GROK_BACKGROUND = re.compile(r"\d+ (?:command|monitor|loop|subagent)s?(?:\s*·\s*\d+ (?:command|monitor|loop|subagent)s?)*\s+still running\b")
GROK_WAITING = re.compile(r"waiting\s*·\s*send a message to interrupt\b")
MAX_DIALOGS = 3          # Claude Code shows the trust dialog first and the MCP dialog after it
WAIT_MS = 30000
SCREEN_LINES = 60


@dataclass(frozen=True)
class DialogOutcome:
    resolved: bool
    refusal: str | None = None      # a dialog the runner recognised and must never answer
    codex_update: bool = False
    codex_updating: bool = False
    codex_ready: bool = False
    screen: str | None = field(default=None, compare=False, repr=False)


def _cursor_keys(screen: str, cursor: str, yes: re.Pattern, no: re.Pattern, back: str) -> tuple[str, ...] | None:
    """Keys that pick the <yes> option from where the cursor is, or None for an unknown layout."""
    for raw in screen.splitlines():
        if cursor not in raw:
            continue
        if yes.search(raw):
            return ("enter",)
        if no.search(raw):
            return (back, "enter")
        continue                # the glyph on an unrelated line above the options: Codex's composer, a header
    return None


def _flat(screen: str) -> str:
    """<screen> as one line for the phrase searches: box-drawing characters dropped, and every run of
    whitespace, line breaks included, one space."""
    return WHITESPACE.sub(" ", BOX_DRAWING.sub("", ANSI_ESCAPE.sub("", screen)))


def codex_update_started(screen: str) -> bool:
    flat = _flat(screen)
    return bool(CODEX_UPDATE_MENU.search(flat) or CODEX_UPDATING.search(flat))


def codex_update_complete(screen: str) -> bool:
    return bool(CODEX_UPDATED.search(_flat(screen)))


def codex_update_running(screen: str) -> bool:
    flat = _flat(screen)
    return bool(CODEX_UPDATING.search(flat) or CODEX_UPDATED.search(flat))


def codex_session_ready(screen: str) -> bool:
    flat = _flat(screen)
    return bool(CODEX_SESSION.search(flat) and not (
        CODEX_UPDATE_MENU.search(flat) or CODEX_UPDATING.search(flat) or CODEX_UPDATED.search(flat)
    ))


def grok_background(screen: str) -> str | None:
    """The background work grok's status line names at the bottom of <screen>, in the line's own words (`1 command
    still running`, `waiting · send a message to interrupt`); None when the line is not there. The bottom-most line
    that matches counts, and its words begin on the glyph's own line: a glyph alone on a line lends itself to none
    of the words below it."""
    lines = [ANSI_ESCAPE.sub("", line) for line in screen.splitlines()[-GROK_STATUS_LINES:]]
    for i in range(len(lines) - 1, -1, -1):
        start = lines[i].lstrip()
        if not start or start[0] not in GROK_STATUS_GLYPHS or not start[1:].strip():
            continue
        text = _flat(" ".join([start[1:], *lines[i + 1:i + 1 + GROK_STATUS_WRAP]])).lstrip()
        found = GROK_BACKGROUND.match(text) or GROK_WAITING.match(text)
        if found:
            return found.group(0)
    return None


def _content_lines(screen: str) -> set[str]:
    """Normalized non-empty content lines of <screen>: ANSI escapes and box-drawing removed, whitespace collapsed."""
    lines: set[str] = set()
    for raw in screen.splitlines():
        line = WHITESPACE.sub(" ", BOX_DRAWING.sub("", ANSI_ESCAPE.sub("", raw))).strip()
        if line:
            lines.add(line)
    return lines


def screen_changed_materially(before: str, after: str) -> bool:
    """Whether <after> changed materially from <before> (e.g., menu/wizard navigation, an unknown modal, or a cleared
    screen) rather than a minor status/mode line update on an idle startup screen."""
    before_lines = _content_lines(before)
    if not before_lines:
        return False
    after_lines = _content_lines(after)
    return len(before_lines & after_lines) < len(before_lines) / 2 or len(after_lines - before_lines) >= 3


def recognize(screen: str, *, kind: str | None = None) -> tuple[str, tuple[str, ...] | None] | None:
    """(dialog, keys) for a known startup dialog, None for any other screen. The keys are None for the
    dialogs the runner never answers (REFUSALS) and for a known dialog whose cursor layout it does not know.

    When <kind> is given, only that CLI's dialogs are checked. The phrases are searched in the flattened screen, so
    a phrase a narrow pane wraps is still found; the cursor is read from the raw lines, and a cursor line the wrap
    left without its option's words gets no key."""
    flat = _flat(screen)
    if kind in (None, "claude"):
        if MCP_DIALOG.search(flat):
            return "claude-mcp", None
        if ADD_DIR_DIALOG.search(flat):
            return "claude-add-dir", None
    if kind in (None, "agy"):
        if AGY_TRUST.search(flat):      # before Claude Code's: agy's dialog says "Yes, I trust this folder" too
            return "agy-trust", None
        if AGY_LOGIN.search(flat):
            return "agy-login", None
    if kind in (None, "claude") and CLAUDE_TRUST.search(flat):
        return "claude-trust", _cursor_keys(screen, CLAUDE_CURSOR, CLAUDE_TRUST, CLAUDE_NO, "down")
    if kind in (None, "codex") and CODEX_TRUST.search(flat):
        return "codex-trust", _cursor_keys(screen, CODEX_CURSOR, CODEX_TRUST, CODEX_NO, "up")
    if kind in (None, "grok") and GROK_TRUST.search(flat):
        return "grok-trust", ("y",)
    return None


def _screen(herdr, name: str) -> str | None:
    """<name>'s visible screen; None when herdr could not read it."""
    return herdr.agent_read(name, source="visible", lines=SCREEN_LINES)


def mcp_check(herdr, name: str, *, kind: str | None = None) -> DialogOutcome:
    """Look for a dialog the runner never answers (REFUSALS) on <name>'s screen once `agent start` succeeded:
    resolved when the screen was read without one, refused with its reason when one is there. A failed read is
    tried once more; when that one fails too, nothing was checked: neither resolved nor refused.

    herdr 0.9.0 takes the MCP dialog with several servers for an idle agent, so `agent start` succeeds
    while it is up. Codex's startup update screen is reported too. No dialog is answered here: herdr
    judged the agent ready, and answering a trust dialog's lingering text could type into a live input."""
    screen = _screen(herdr, name)
    if screen is None:
        screen = _screen(herdr, name)
    if screen is None:
        return DialogOutcome(resolved=False)
    found = recognize(screen, kind=kind)
    if found is not None and found[0] in REFUSALS:
        return DialogOutcome(resolved=False, refusal=REFUSALS[found[0]], screen=screen)
    check_codex = kind in (None, "codex")
    return DialogOutcome(resolved=True,
                         codex_update=check_codex and codex_update_started(screen),
                         codex_updating=check_codex and codex_update_running(screen),
                         codex_ready=check_codex and codex_session_ready(screen),
                         screen=screen)


def _settle(herdr, name: str, *, kind: str | None = None) -> tuple[tuple[str, tuple[str, ...] | None] | None, bool, str | None]:
    """Return the dialog, whether its screen was read after an idle wait, and that screen.

    A wait that failed other than by timing out leaves no settled screen to look at: (None, False, None),
    and nothing more is sent. A last read that failed checked nothing, so the agent is not resolved on it."""
    waited = herdr.agent_wait(name, until="idle", timeout_ms=WAIT_MS)
    if not waited.ok and waited.error_code != "timeout":
        return None, False, None
    screen = _screen(herdr, name)
    found = recognize(screen or "", kind=kind)
    if found is None and not waited.ok:
        # The answered dialog is gone after a timed-out wait: the agent may only be slow to turn idle
        # (project MCP servers starting), so give it one more wait, and look again after it: herdr
        # calls the MCP dialog idle, so the wait alone proves nothing.
        waited = herdr.agent_wait(name, until="idle", timeout_ms=WAIT_MS)
        if not waited.ok and waited.error_code != "timeout":
            return None, False, None
        screen = _screen(herdr, name)
        found = recognize(screen or "", kind=kind)
    return found, waited.ok and screen is not None, screen


def resolve_startup_dialog(herdr, name: str, *, kind: str | None = None) -> DialogOutcome:
    """Answer the trust dialogs of Claude Code, Codex and Grok; refuse Claude Code's MCP approval dialog, its dialog
    for a directory given with --add-dir, and agy's trust and login screens.

    Each dialog is answered at most once: seen again on any later look, it is stale text or stuck, and a
    second key could pick "No, exit" or "Quit" or land in a live input. The agent is resolved only when
    it turned idle and the look after that read its screen and found no dialog."""
    answered: set[str] = set()
    idle = False
    screen = _screen(herdr, name)
    found = recognize(screen or "", kind=kind)
    while found is not None:
        dialog, keys = found
        if dialog in REFUSALS:
            return DialogOutcome(resolved=False, refusal=REFUSALS[dialog], screen=screen)
        if dialog in answered or len(answered) == MAX_DIALOGS or not keys:
            return DialogOutcome(resolved=False, screen=screen)
        if not herdr.agent_send_keys(name, *keys).ok:
            return DialogOutcome(resolved=False, screen=screen)
        answered.add(dialog)
        found, idle, screen = _settle(herdr, name, kind=kind)
    text = screen or ""
    check_codex = kind in (None, "codex")
    return DialogOutcome(resolved=idle,
                         codex_update=check_codex and codex_update_started(text),
                         codex_updating=check_codex and codex_update_running(text),
                         codex_ready=check_codex and codex_session_ready(text),
                         screen=screen)
