import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from herdr_review import PROMPTS_DIR
from herdr_review.gitutil import UntrackedFile
from herdr_review.pool import check_review_file
from herdr_review.render import placeholders, render_file, runner_cmd
from herdr_review.runner import DRIFT_GONE
from herdr_review.scope import (
    design_workspace_rules,
    exclusive_rules,
    fixer_skeleton,
    kind_rules,
    orchestrator_fixer_dialog_rule,
    reviewer_steps,
    supervision_rules,
)

NO_COMMIT = "Commit nothing. The change under review is uncommitted work"
EXPECTED = {
    "terminal.md": {"FILE"},
    "reviewer.md": {"DESCRIPTION", "PLAN_REFERENCE", "REPO", "BASE_REF", "MERGE_BASE", "RESULT_PATH", "REVIEWER", "SCOPE_STEPS", "SCRATCH_DIR", "EXCLUSIVE_RULES", "KIND_RULES"},
    "fixer-auto.md": {"RUN_DIR", "COMMIT_RULES", "EXCLUSIVE_RULES", "KIND_RULES"},
    "fixer-decision.md": {"RUN_DIR", "COMMIT_RULES", "EXCLUSIVE_RULES", "KIND_RULES"},
    "agy.md": {"RUNNER", "GIT_COMMANDS"},
    "agy-orchestrator.md": {"RUNNER"},
    "agy-delegate.md": {"RUNNER"},
    "codex-delegate.md": {"RUNNER"},
    "exclusive.md": {"RUNNER"},
    "fixer-commit-auto.md": {"RUN_DIR", "RUNNER"},
    "fixer-commit-decision.md": {"RUN_DIR", "RUNNER"},
    "fixer-commit-none.md": {"RUN_DIR"},
    "scope-commits.md": {"MERGE_BASE", "UNCOMMITTED"},
    "scope-worktree.md": {"MERGE_BASE", "UNTRACKED"},
    "supervise-reviewers.md": {"RUNNER", "RUNNER_DQUOTED", "RUN_DIR", "CHECKIN_SEC", "FIXER_DIALOG_RULE"},
    "design-reviewer.md": {
        "WORKDIR", "REVIEWER", "DESIGN_REFERENCE", "PLAN_REFERENCE", "CONTEXT_REFERENCE", "NOTES",
        "WORKSPACE_RULES", "RESULT_PATH", "SCRATCH_DIR", "EXCLUSIVE_RULES", "KIND_RULES",
    },
    "design-caller.md": {
        "RUN_ID", "RUN_DIR", "RUNNER", "WORKDIR", "IS_GIT", "DOCS_BLOCK", "REVIEWERS",
        "AUTODECIDE", "CHECKIN_SEC", "SUPERVISION_RULES",
    },
    "delegate.md": {
        "RUN_ID", "RUN_DIR", "RUNNER", "WORKDIR", "BRANCH", "PROFILE", "AGENT_NAME", "MODE",
        "SKILL_NAME", "SKILL_BARE_NAME", "SUBAGENT_GATE_RULE", "PLAN_CANONICAL", "PLAN_FALLBACK",
        "DESIGN_REFERENCE", "CONTEXT_REFERENCE", "INSTRUCTIONS_REFERENCE", "KIND_RULES",
    },
    "orchestrator.md": {
        "RUN_DIR", "RUNNER", "RUN_ID", "REPO", "BRANCH", "BASE_REF", "MERGE_BASE", "REVIEWERS", "ORCH_NAME",
        "FIXER_NAME", "FIXER_PROFILE", "AUTODECIDE", "LAYOUT", "CHECKIN_SEC", "DESCRIPTION", "PLAN_REFERENCE",
        "FIXER_AUTO_SKELETON", "FIXER_DECISION_SKELETON", "START_HEAD", "SCOPE", "UNCOMMITTED_COUNT", "KIND_RULES",
        "SUPERVISION_RULES",
    },
}


def render_orchestrator(**overrides) -> str:
    values = {k: "v" for k in EXPECTED["orchestrator.md"]}
    values["CHECKIN_SEC"] = 300
    values.update(overrides)
    raw_runner = values["RUNNER"]
    values["RUNNER"] = runner_cmd(raw_runner)
    values["SUPERVISION_RULES"] = supervision_rules(
        raw_runner,
        values["RUN_DIR"],
        values["CHECKIN_SEC"],
        fixer_rule=orchestrator_fixer_dialog_rule(values["RUN_DIR"], values["FIXER_NAME"]),
    )
    return render_file(PROMPTS_DIR / "orchestrator.md", values)


class PromptTemplatesTest(unittest.TestCase):
    def test_placeholder_sets(self):
        self.assertEqual(set(EXPECTED), {p.name for p in PROMPTS_DIR.glob("*.md")})
        for name, expected in EXPECTED.items():
            with self.subTest(name=name):
                text = (PROMPTS_DIR / name).read_text(encoding="utf-8")
                self.assertEqual(placeholders(text), expected)

    def test_terminal_line(self):
        self.assertEqual(render_file(PROMPTS_DIR / "terminal.md", {"FILE": "/r/x.md"}).strip(), "Read /r/x.md and follow it exactly.")

    def test_reviewer_prompt_has_required_headings_and_rules(self):
        values = {k: "v" for k in EXPECTED["reviewer.md"]}
        values["SCOPE_STEPS"] = "1. step one\n2. step two"
        values["SCRATCH_DIR"] = "/run/scratch/codex"
        text = render_file(PROMPTS_DIR / "reviewer.md", values)
        for heading in ("### Strengths", "### Critical Issues", "### Important Issues", "### Minor Issues", "### Assessment"):
            self.assertIn(heading, text)
        self.assertIn("1. step one\n2. step two\n\n3. Read the modified files", text)
        self.assertIn("goes under `/run/scratch/codex`", text)
        self.assertIn("not into /tmp", text)
        self.assertIn("tracked or untracked", text)
        self.assertIn("DONE", text)
        self.assertIn("gitignored", text)
        self.assertNotIn("git ls-files --others", text)
        self.assertIn("Apart from your review file", text)

    def test_a_reviewers_copy_of_the_repository_registers_nothing_in_it(self):
        values = {k: "v" for k in EXPECTED["reviewer.md"]}
        values.update(REPO="/repo", SCRATCH_DIR="/run/scratch/codex")
        reviewer = render_file(PROMPTS_DIR / "reviewer.md", values)
        self.assertIn('Copy the repository with `git clone "/repo" "/run/scratch/codex/repo"`.', reviewer)
        # the flags keep the patch intact under diff.external, color.ui=always, a textconv driver and diff.noprefix,
        # and the copy exact under apply.whitespace; an empty patch, only untracked files uncommitted, applies too
        self.assertIn('When the change under review includes uncommitted work, bring it along with `git -C "/repo" diff'
                      ' --binary --no-color --no-ext-diff --no-textconv --src-prefix=a/ --dst-prefix=b/ HEAD'
                      ' | git -C "/run/scratch/codex/repo" apply --allow-empty --whitespace=nowarn`, and copy the'
                      ' untracked files of the change over.', reviewer)
        for unquoted in ("git clone /repo", "git -C /repo ", "git -C /run/scratch/codex/repo "):   # a path with a space
            self.assertNotIn(unquoted, reviewer)
        self.assertIn("Never use `git worktree add`: it registers the copy in the repository and can create a branch"
                      " there.", reviewer)
        # a linked worktree's `.git` is a file: git in a copy of it moves the owner's HEAD and commits on its branch
        self.assertIn("Never run git in a copy made with `cp` or `rsync`: in a linked worktree `.git` is a file that points"
                      " back at the repository, so such a copy shares its HEAD, index and branches.", reviewer)
        self.assertNotIn("cp -a", reviewer)
        orchestrator = render_orchestrator(RUN_DIR="/run")
        rule = orchestrator[orchestrator.index("       - a reviewer:"):orchestrator.index("       - the fixer:")]
        self.assertIn("`git worktree add` counts as a write into the repository, even with a path under the scratch directory", rule)
        # a reviewer refused for `git worktree add <scratch>/copy` already had its copy under scratch; no backticks
        # in the message: the orchestrator runs it in a shell, inside double quotes
        self.assertIn('`herdr agent prompt <name> "Do not write into the repository or outside your scratch directory, except'
                      ' your review file. Put experiments under /run/scratch/<profile>/. Copy the repository with git clone,'
                      ' never with git worktree add."`', rule)

    def test_the_worktree_steps_say_how_a_quoted_name_is_written(self):
        text = reviewer_steps("worktree", "abc123", [], [UntrackedFile("Icon\r", 0)], Path("/run/uncommitted.txt"), Path("/run/untracked.txt"))
        self.assertIn("- `\"Icon\\r\"` (0 B)", text)
        self.assertIn("A name in double quotes is written the way git quotes a path, with C escapes and each byte that is not"
                      " UTF-8 as three-digit octal; in a shell, `$'…'` with the same escapes names the file: `$'caf\\351.py'`,"
                      " `$'Icon\\r'`.", text)

    def test_fixer_skeletons_mention_report_and_done(self):
        for kind in ("auto", "decision"):
            text = fixer_skeleton(kind, "commits", "/run")
            self.assertIn("/run/", text)
            self.assertIn("DONE", text)
            self.assertIn("Do not push", text)

    def test_in_the_worktree_scope_the_fixer_commits_nothing(self):
        for kind in ("auto", "decision"):
            with self.subTest(kind=kind):
                worktree = fixer_skeleton(kind, "worktree", "/run")
                self.assertIn(NO_COMMIT, worktree)
                self.assertIn("applied, not committed: the review covers uncommitted work", worktree)
                self.assertNotIn("git commit", worktree)
                self.assertNotIn("git add <file>", worktree)
                self.assertIn(f"/run/fix-{'auto' if kind == 'auto' else '<ORCHESTRATOR: n>'}-report.md", worktree)
                self.assertNotIn("{", worktree)
                commits = fixer_skeleton(kind, "commits", "/run")
                self.assertNotIn(NO_COMMIT, commits)
                self.assertNotIn("the review covers uncommitted work", commits)
                self.assertIn('git commit --only -F "/run/fix-', commits)
                self.assertNotIn("{", commits)

    def test_the_worktree_commit_rule_leaves_the_skip_rule_in_force(self):
        for kind in ("auto", "decision"):
            with self.subTest(kind=kind):
                text = fixer_skeleton(kind, "worktree", "/run")
                self.assertIn("Report each fix you apply as `applied, not committed: the review covers uncommitted work`", text)
                self.assertIn("The Rules above still hold: a fix that would delete, move or rename a path listed in /run/uncommitted.txt", text)
                self.assertIn("is not applied, and is reported `skipped: <path> holds the user's uncommitted work; left to the user`", text)
                self.assertNotIn("Apply each fix in full", text)                # it read as covering the fixes to skip too

    def test_the_orchestrator_leaves_an_agent_busy_with_background_work_alone(self):
        text = render_orchestrator()
        self.assertIn("`screen_changed` (did the screen change since the previous `wait`?), `reason`, `background`.", text)
        self.assertIn("`working` with `background` set → it waits for its own work. Keep waiting, and send it no keys and"
                      " no prompt, however long its screen stays the same.", text)
        self.assertIn("`working` without `background`, with `screen_changed: false` on two consecutive waits →", text)
        self.assertIn("`N queued, Enter to send now` there means a prompt waits in grok's queue. grok delivers that prompt"
                      " when the agent's turn ends; Enter would send it at once and cut the turn short. Never press Enter"
                      " or any other key in such a tab — unless `run wait` reports the agent `blocked`: a dialog is"
                      " answered whatever runs in the background, with the dialog's own keys, as the `blocked` rules"
                      " above say.", text)
        self.assertIn("A grok agent may only hold the prompt in its queue while it waits for its own background work",
                      text)
        self.assertIn("Stop when the fixer is `idle` or `done`; while its `background` is set, the runner keeps it"
                      " `working`.", text)

    def test_orchestrator_prompt_renders_and_names_every_subcommand(self):
        text = render_orchestrator(RUNNER="/opt/hr/bin/herdr-review")
        for sub in ("run start-reviewers", "run wait", "run collect", "run prompt", "run fail", "run start-fixer", "run notify", "run phase", "run finish", "run autodecide"):
            self.assertIn(sub, text)
        self.assertIn("/opt/hr/bin/herdr-review run wait", text)
        self.assertNotIn('"/opt/hr/bin/herdr-review"', text)
        self.assertNotIn("{", text.replace("{\"", ""))  # no leftover placeholders except JSON examples
        for phrase in ("Phase 1", "Phase 6", "Red flags", "AUTO", "DISPUTED", "DISMISSED", "Проверка решения"):
            self.assertIn(phrase, text)
        self.assertIn("30 s", text)
        self.assertNotIn("within 5 s", text)


    def test_orchestrator_prompt_documents_the_mid_run_autodecide_switch(self):
        text = render_orchestrator(RUNNER="/opt/hr/bin/herdr-review")
        self.assertIn("/opt/hr/bin/herdr-review run autodecide", text)
        self.assertIn("«авто»", text)                 # the answer that flips the mode
        self.assertIn("initial autodecide", text)     # the run facts no longer claim to be current

    def test_orchestrator_guides_reading_fixer_screen_on_prompt_stalled(self):
        text = render_orchestrator(RUNNER="/opt/hr/bin/herdr-review", RUN_DIR="/run", FIXER_NAME="hr-fixer")
        phase4 = text[text.index("## Phase 4"):text.index("## Phase 5")]
        phase5 = text[text.index("## Phase 5"):text.index("## Phase 6")]
        for name, section, task_file in (
            ("Phase 4", phase4, "/run/fix-auto.md"),
            ("Phase 5", phase5, "/run/fix-<i>.md"),
        ):
            with self.subTest(section=name):
                self.assertIn('state: "prompt_stalled"', section)
                self.assertIn("herdr agent read hr-fixer --source visible --lines 80", section)
                self.assertIn("never treat `idle` immediately after `prompt_stalled` as a completed task", section)
                self.assertIn(f'run prompt hr-fixer --file "{task_file}" --retry --run "/run"', section)
                self.assertIn('run fail hr-fixer --reason "fixer prompt stalled" --run "/run"', section)
                self.assertIn("proceed to `run wait` only if the screen shows it working or already finished", section)
                self.assertLess(
                    section.index("run prompt hr-fixer --file"),
                    section.index("herdr agent read hr-fixer --source visible --lines 80"),
                )
                self.assertLess(
                    section.index("herdr agent read hr-fixer --source visible --lines 80"),
                    section.index("run wait --agent hr-fixer"),
                )

    def test_supervise_reviewers_and_design_caller_document_start_reviewers_timeout(self):
        runner = "/opt/hr/bin/herdr-review"
        run_dir = "/run"
        sup = supervision_rules(runner, run_dir, 300)
        self.assertIn("Starting several reviewers (especially `agy` with startup waits and retries) can take over a minute", sup)
        self.assertIn("when your shell tool stops a command after a timeout of its own, give this call a longer one", sup)
        caller = render_file(PROMPTS_DIR / "design-caller.md", {
            "RUN_ID": "dr01",
            "RUN_DIR": run_dir,
            "RUNNER": runner,
            "WORKDIR": "/repo",
            "IS_GIT": "true",
            "DOCS_BLOCK": "- design: `/repo/docs/design.md` (original)",
            "REVIEWERS": "  - `dr01-codex` — profile `codex`",
            "AUTODECIDE": "false",
            "CHECKIN_SEC": 300,
            "SUPERVISION_RULES": sup,
        })
        self.assertIn("`run start-reviewers` can exceed 1–2 minutes when starting several tabs or `agy` reviewers with startup waits and retries", caller)

    def test_orchestrator_persists_phase_5_decisions_to_decisions_md(self):
        text = render_orchestrator(RUN_DIR="/run")
        phase4 = text[text.index("## Phase 4"):text.index("## Phase 5")]
        phase5 = text[text.index("## Phase 5"):text.index("## Phase 6")]
        red_flags = text[text.index("## Red flags"):]

        # decisions.md must be referenced in Phase 4 failure path, Phase 5, and Red flags
        for name, section in (("Phase 4", phase4), ("Phase 5", phase5), ("Red flags", red_flags)):
            with self.subTest(section=name):
                self.assertIn("/run/decisions.md", section)

        # Phase 4 fixer failure stub when D > 0
        for phrase in (
            "D > 0",
            "## [Спорное j/D] #N <title>",
            "### Итог: не разобрано — <причина>",
        ):
            self.assertIn(phrase, phase4)

        # Phase 5 heading links disputed issue to issues.md #N, and D = 0 creates no file
        self.assertIn("do not create `/run/decisions.md`", phase5)
        self.assertIn("## [Спорное i/D] #N <title>", phase5)
        self.assertIn("`#N` is the issue number in `issues.md`", phase5)

        # Append-only without overwrite
        for phrase in (
            "append to the end of `/run/decisions.md`",
            "preserving all previous entries",
            "never overwrite",
        ):
            self.assertIn(phrase, phase5)

        # Write-before-wait durability (interactive & autodecide) and two-step ### Итог append
        for phrase in (
            "before `run notify` and ending your turn in interactive mode",
            "before applying the decision in `autodecide` mode (including `### Проверка решения`)",
            "once the issue is settled",
            "First append the analysis block to `/run/decisions.md`, then",
            "append only `### Проверка решения`",
        ):
            self.assertIn(phrase, phase5)
        self.assertLess(
            phase5.index("First append the analysis block to `/run/decisions.md`, then"),
            phase5.index("run notify --title"),
        )

        # ### Итог template linking to fix-<n>-report.md or без правки
        for phrase in (
            "### Итог",
            "Решение: <пользователь / autodecide / единственный адекватный вариант> — <выбранный вариант / «не исправлять»>.",
            "Пометка «под вопросом»: <причина>",
            "Правка: <fix-<n>-report.md — hash коммита | fix-<n>-report.md — применено, не закоммичено: причина | fix-<n>-report.md — не применено: причина | без правки>.",
            "Правка: без правки.",
            "fix-<i>-report.md",
        ):
            self.assertIn(phrase, phase5)

        # «стоп» handling appends outcomes for current and remaining disputed issues
        for phrase in (
            "отложено по «стоп» (рекомендация: Вариант X)",
            "## [Спорное j/D] #N <title>",
            "### Итог: отложено по «стоп» (рекомендация: Вариант X)",
        ):
            self.assertIn(phrase, phase5)

        # Mid-Phase 5 fixer failure preserves the current issue's Решение: with Правка: не применено: <причина>
        # and uses ### Итог: не разобрано — <причина> stubs only for remaining untouched disputed issues (j > i)
        self.assertIn("fixer fails mid-Phase 5", phase5)
        mid_fail = phase5[phase5.index("fixer fails mid-Phase 5"):phase5.index("3. Check the report")]
        for phrase in (
            "current issue `i`",
            "preserving the chosen `Решение:`",
            "Пометка «под вопросом»",
            "Правка: не применено: <причина>",
            "## [Спорное j/D] #N <title>",
            "### Итог: не разобрано — <причина>",
            "remaining untouched disputed issue (`j > i`)",
        ):
            self.assertIn(phrase, mid_fail)
        self.assertLess(
            mid_fail.index("Правка: не применено: <причина>"),
            mid_fail.index("### Итог: не разобрано — <причина>"),
        )
        self.assertNotIn("`### Итог: не разобрано — <причина>` to `/run/decisions.md` beneath the current issue", mid_fail)

        # Red flags row against skipping or overwriting decisions.md
        self.assertIn(
            "| Skipping `/run/decisions.md` in Phase 5 or overwriting earlier entries |",
            red_flags,
        )
        self.assertIn("preserving all previous entries", red_flags)

        # No new or leftover placeholders
        self.assertNotIn("{", text.replace('{"', ""))

    def test_fixer_skeletons_protect_the_users_files_and_follow_the_repository_style(self):
        for name, message in (("fixer-auto.md", "/run/fix-auto-commit.txt"), ("fixer-decision.md", "/run/fix-<ORCHESTRATOR: n>-commit.txt")):
            with self.subTest(name=name):
                text = fixer_skeleton(name[len("fixer-"):-len(".md")], "commits", "/run")
                self.assertIn("/run/uncommitted.txt", text)
                self.assertIn("has no copy in git", text)
                self.assertIn("applied, not committed", text)
                self.assertIn("committed whole or not at all", text)
                self.assertIn("git status --porcelain --untracked-files=all -- <file>", text)   # whatever status.showUntrackedFiles says
                self.assertNotIn("git status --porcelain -- <file>", text)
                self.assertIn("holds the user's uncommitted work; left to the user", text)
                self.assertIn(f'git commit --only -F "{message}" --', text)
                self.assertIn("git log -n 20", text)
                self.assertIn("Do not mention the review", text)
                self.assertIn("Add no trailers", text)
                # git drops a blank line before the subject, and a `#` subject under commit.cleanup=strip
                self.assertIn("Start the file with the subject line, with no blank line before it, and never start the"
                              " subject with `#`", text)
                self.assertNotIn("review: auto-fix", text)
                self.assertNotIn('-m "', text)
                self.assertIn("no commit", text)
                self.assertIn("applied, not committed: changed during the review", text)
                self.assertIn('under "Files changed during the review"', text)
                self.assertNotIn("already modified by a reviewer", text)
                self.assertIn("Generated with", text)
                if name == "fixer-decision.md":
                    self.assertIn("Problem: <ORCHESTRATOR:", text)
                else:                                   # --only commits a file whole, the other fix's change too
                    self.assertIn("Apply every fix first, then decide what to commit", text)
                    self.assertIn("applied, not committed: shares <file> with an uncommitted fix", text)
                    self.assertIn("Commit once, with only the files of the fixes still marked `done`", text)
                    # the message comes after the decision and holds only what is committed
                    self.assertIn("Only then write the commit message, for the fixes still marked `done`", text)
                    self.assertIn("one line per fix still marked `done`", text)
                    self.assertLess(text.index("then decide what to commit"), text.index("write the commit message"))

    def test_the_fixers_commit_goes_through_the_build_queue_and_keeps_paths_with_a_space_whole(self):
        runner = "/opt/my hr/bin/herdr-review"
        for kind, message in (("auto", "fix-auto-commit.txt"), ("decision", "fix-<ORCHESTRATOR: n>-commit.txt")):
            with self.subTest(kind=kind):
                text = fixer_skeleton(kind, "commits", "/my runs/hr1", runner)
                commands = re.findall(r"`([^`]*git commit --only -F [^`]*)`", text)
                self.assertEqual(len(commands), 1)
                args = shlex.split(commands[0])
                self.assertEqual(args[:6], [runner, "exclusive", "--", "git", "commit", "--only"])
                self.assertEqual(args[args.index("-F") + 1], f"/my runs/hr1/{message}")

    def test_the_fixers_commit_rules_say_what_a_busy_queue_and_a_failed_wrapper_mean(self):
        for kind in ("auto", "decision"):
            with self.subTest(kind=kind):
                text = fixer_skeleton(kind, "commits", "/run", "/opt/hr/bin/herdr-review")
                self.assertIn("means nothing was committed: run the same commit again later", text)
                self.assertIn("`applied, not committed: the build queue failed: <that line>`", text)

    def test_orchestrator_prompt_names_the_dialogs_and_protects_the_users_files(self):
        text = render_orchestrator(RUNNER="/opt/hr/bin/herdr-review", RUN_DIR="/run")
        for phrase in (
            "new MCP servers found in this project", "not even with Esc", "Trust and continue", "Grok — `y`",
            "/run/uncommitted.txt", "/run/scratch/<profile>/", "вне изменения: ваш незакоммиченный файл",
            "применено, не закоммичено", "log --oneline --first-parent --no-color --no-show-signature v..HEAD", "rev-parse HEAD",
            "/run/reviews/<profile>.md", "except your review file", "everything else its task file asks for",
            'cursor is on "Quit"', "--name-only", "the user went on editing their own files",
            "In scope `worktree` the fixer commits nothing", "применено, не закоммичено: ревью незакоммиченной работы — закоммитьте сами",
            '("Adding a new directory:" over "No, exit" / "Yes, add it") → never answer it',
            'run fail <name> --reason "add-dir trust dialog"', "Answering Claude Code's dialog for a directory passed with `--add-dir`",
        ):
            self.assertIn(phrase, text)
        self.assertNotIn("--stat", text)
        self.assertNotIn("unprotected file", text)
        self.assertNotIn("review(auto-decide)", text)
        self.assertNotIn("review: auto-fix", text)

    def test_the_orchestrator_answers_opencodes_dialogs_and_never_always_allow(self):
        text = render_orchestrator(RUNNER="/opt/hr/bin/herdr-review", RUN_DIR="/run", CHECKIN_SEC=300)
        for phrase in (
            "OpenCode's permission dialog — `△ Permission required` over `Allow once` · `Always allow` · `Reject` — is decided by the rules above, but no letter answers it",
            "confirm with `enter` while the cursor is on `Allow once`, where it starts",
            "refuse with `esc`, then `enter` if a `Reject permission` box opens",
            "Never select `Always allow`: OpenCode keeps it for this project in every later session",
            "OpenCode asks in a `Questions` form, and herdr sends no prompt while it is open: dismiss the form with `esc`",
            "quota or API error (OpenCode's: a red `Error: …` line under its reply)",
            "| Selecting `Always allow` in OpenCode's permission dialog | `enter` on `Allow once`, or `esc` to refuse. |",
            "The call can take all of those 300 s: when your shell tool stops a command after a timeout of its own, give this call a longer one.",
            "(an OpenCode agent: two such calls, one right after the other — its first `esc` only arms the interrupt)",
            "stuck → `esc` (OpenCode: twice, as in Phase 2) and",
        ):
            self.assertIn(phrase, text)

    def test_drift_is_worded_as_a_change_of_the_tree_not_of_a_reviewer(self):
        texts = {"orchestrator.md": render_orchestrator()}
        for kind in ("auto", "decision"):
            for scope in ("commits", "worktree"):
                texts[f"fixer-{kind} ({scope})"] = fixer_skeleton(kind, scope, "/run")
        for name, text in texts.items():
            with self.subTest(name=name):
                self.assertIn("Files changed during the review", text)
                for old in ("Files a reviewer already changed", "changed by a reviewer", "a reviewer already changed"):
                    self.assertNotIn(old, text)
        self.assertIn("`drift_status` lists the `git status --short` lines that are new since launch", texts["orchestrator.md"])

    def test_every_prompt_that_introduces_the_uncommitted_list_says_how_to_read_it(self):
        texts = {"orchestrator.md": render_orchestrator()}
        for kind in ("auto", "decision"):
            for scope in ("commits", "worktree"):
                texts[f"fixer-{kind} ({scope})"] = fixer_skeleton(kind, scope, "/run")
        # the commits-scope reviewer matches the list against `git diff` for a file of the change with uncommitted edits
        texts["scope-commits.md"] = reviewer_steps("commits", "abc123", [" M a.txt"], [], Path("/run/uncommitted.txt"), Path("/run/untracked.txt"))
        for name, text in texts.items():
            with self.subTest(name=name):
                # git prints a quoted untracked directory as `?? "my notes/"`: the path ends in `/`, the entry does not
                self.assertRegex(text, "[Aa]n entry whose path ends in `/` covers everything under that directory")
                self.assertIn("Each entry is a `git status --short` line: a two-character status such as `??` or ` M`, a"
                              " space, then the path — in double quotes with C escapes when it holds a space or another"
                              " special character, and `old -> new` for a rename.", text)
                # `git status --short` quotes `my notes/`; `git … --name-only` and `git diff` do not
                command = "`git diff`" if name == "scope-commits.md" else "`git … --name-only`"
                self.assertIn(f"{command} leaves a path unquoted when a space is its only special character, so compare"
                              " paths, not their quoting: `?? \"my notes/\"` is the untracked directory `my notes/`.", text)
                self.assertNotRegex(text, "[Aa]n entry ending in `/`")
                for old in ("two status letters", "a path that only holds spaces"):        # `??`, ` M`; a path of spaces
                    self.assertNotIn(old, text)

    def test_the_drift_step_names_uncommitted_work_gone_since_launch(self):
        text = render_orchestrator()
        for phrase in (
            f"the lines that are gone since launch, each marked `{DRIFT_GONE.strip()}`",     # the runner's own mark
            "A gone line means uncommitted work that was there at launch no longer shows",
            "no longer shows — reverted, stashed or committed, by an agent or by the user",     # committed loses nothing
            "больше не видны — откачены, убраны в stash или закоммичены",
            "name it plainly to the user and in the report's drift section",
        ):
            self.assertIn(phrase, text)
        self.assertNotIn("a file uncommitted then changed again", text)
        for lost in ("пропали", "пропавшую"):                                              # committed work is not lost
            self.assertNotIn(lost, text)

    def test_the_drift_step_names_a_file_inside_an_untracked_directory_of_the_launch(self):
        text = render_orchestrator()
        step = text[text.index("Then look at `drift`"):text.index("If `collect` reports zero")]
        self.assertIn("says in one line that none is new or gone: a file appeared, changed or was deleted inside an"
                      " untracked directory that was already there at launch", step)   # `?? dir/` of the launch collapses it
        self.assertNotIn("went inside", text)                                          # it read as "entered"

    def test_phase_3_verifies_a_file_with_uncommitted_edits_against_the_reviewed_commits(self):
        text = render_orchestrator(RUN_DIR="/run", REPO="/repo")
        aggregate = text[text.index("## Phase 3"):text.index("## Phase 4")]
        self.assertIn('In scope `commits`, verify a file listed in `/run/uncommitted.txt` against'
                      ' `git -C "/repo" show HEAD:<path>`, not the working tree', aggregate)

    def test_the_orchestrators_fixer_rules_follow_the_scope(self):
        text = render_orchestrator(RUN_DIR="/run", REPO="/repo", FIXER_NAME="hr-fixer")
        for phrase in (
            "In scope `commits` committing its fixes is its job too → confirm",
            'In scope `worktree` it commits nothing: any `git add` or `git commit` → refuse with the dialog\'s own "no" option',
            'herdr agent prompt hr-fixer "Stage nothing and commit nothing: nothing is committed in this scope',
            'In scope `worktree`, note what `git -C "/repo" rev-parse HEAD` prints',
            "that HEAD did not move during the task", "never ask the fixer to commit, rewrite or undo anything in this scope",
            "in scope `worktree` only that HEAD did not move, with no prompt to commit",
        ):
            self.assertIn(phrase, text)
        self.assertNotIn("changing repository files and committing them is its job", text)
        commits = text[text.index("In scope `commits`, first make sure"):text.index("In both scopes")]
        self.assertIn("Commit your changes now", commits)                  # the prompts to commit are scope `commits` only
        self.assertIn("its fixes count as `done` without a commit", commits)
        self.assertEqual(text.count("Commit your changes now"), 1)

    def test_in_the_commits_scope_the_fixer_may_not_stage_a_path_changed_during_the_review(self):
        text = render_orchestrator(RUN_DIR="/run")
        rule = text[text.index("       - the fixer:"):text.index("     * a question about the task")]
        self.assertIn('staging or committing a path from `/run/uncommitted.txt` or from "Files changed during the review"'
                      " in its task file (`git add <path>`, `git commit … -- <path>`) → refuse", rule)   # as its own rule says

    def test_in_the_worktree_scope_a_moved_head_is_not_blamed_on_the_fixer(self):
        text = render_orchestrator(REPO="/repo")
        worktree = text[text.index("In scope `worktree` the fixer commits nothing"):text.index("In scope `commits`, first make sure")]
        for phrase in (                                                  # the user may commit during a fixer task too
            'When HEAD moved during the task, list the new commits with'
            ' `git -C "/repo" log --oneline --first-parent --no-color --no-show-signature <the noted hash>..HEAD`',
            "record a commit as the fixer's only when the fixer's report names its hash",
            "«HEAD сдвинулся во время задачи фиксера: <hash> <тема> — коммит фиксера или ваш»",
            "never ask the fixer to commit, rewrite or undo anything in this scope",
        ):
            self.assertIn(phrase, worktree)
        self.assertNotIn("a commit made anyway (HEAD moved)", text)
        self.assertIn("in scope `worktree` only that HEAD did not move, with no prompt to commit, and when it moved, its new"
                      " commits listed and recorded as in Phase 4", text)

    def test_orchestrator_checks_that_a_fix_commit_is_the_one_the_task_made(self):
        text = render_orchestrator(RUN_DIR="/run")
        for phrase in (
            'the first non-empty line of the commit\'s message (`git -C "v" log -1 --no-color --no-show-signature --format=%B <hash>`)',
            "must equal the first non-empty line of `/run/fix-auto-commit.txt`, trailing whitespace ignored",
            "compare those lines, not whole messages: a commit-msg hook may append trailers, and git drops leading blank"
            " lines and trailing spaces from a message",
            "with the first non-empty line of its message compared to the first non-empty line of `/run/fix-<i>-commit.txt`,"
            " trailing whitespace ignored",
            "must differ from `v` and from every hash an earlier fix of this run reported",
            "its fixes count as `done` without a commit", "применено, не закоммичено: коммит не создан",
        ):
            self.assertIn(phrase, text)
        self.assertNotIn("--format=%s", text)        # git's subject joins the first paragraph into one line
        for old in ("the first line of", "compare first lines"):                # a leading blank line fails that check
            self.assertNotIn(old, text)

    def test_the_report_takes_the_runs_commits_from_git_only_while_the_branch_holds_the_start_head(self):
        text = render_orchestrator(REPO="/repo", START_HEAD="abc123")
        report = text[text.index("## Phase 6"):text.index("## Red flags")]
        for phrase in (
            'git -C "/repo" merge-base --is-ancestor abc123 HEAD',
            'git -C "/repo" log --oneline --first-parent --no-color --no-show-signature abc123..HEAD',   # a merge of the base brings none of its commits
            "«ветку переписали во время прогона (rebase, amend, reset или смена ветки) — git не отделит коммиты"
            " прогона; ниже коммиты фиксера по его отчётам»",
            "the fix commits you noted from the fixer's reports — the same hashes you pass to `run finish --commits`",
        ):
            self.assertIn(phrase, report)
        self.assertLess(report.index("merge-base --is-ancestor"), report.index("log --oneline --first-parent --no-color --no-show-signature abc123..HEAD"))

    def test_the_report_takes_the_runs_commits_from_git_only_on_the_branch_of_the_launch(self):
        text = render_orchestrator(REPO="/repo", START_HEAD="abc123", BRANCH="feat")
        report = text[text.index("## Phase 6"):text.index("## Red flags")]
        # a branch made from the branch of the launch still holds the HEAD of the launch: the ancestor check passes
        branch = '`git -C "/repo" rev-parse --abbrev-ref HEAD` prints `feat`'
        ancestor = '`git -C "/repo" merge-base --is-ancestor abc123 HEAD` succeeds'
        range_ = '`git -C "/repo" log --oneline --first-parent --no-color --no-show-signature abc123..HEAD`'
        for phrase in (branch, ancestor, range_, "Otherwise the branch was switched or rewritten during the run"):
            self.assertIn(phrase, report)
        self.assertLess(report.index(branch), report.index(range_))
        self.assertLess(report.index(ancestor), report.index(range_))

    def test_every_command_of_the_orchestrator_that_prints_commits_ignores_colour_and_signatures(self):
        text = render_orchestrator(REPO="/repo")
        commands = [c for c in re.findall(r'`(git -C "/repo" [^`]*)`', text) if re.search(r" (log|show) ", c)]
        printing = [c for c in commands if " show HEAD:" not in c]         # a blob read prints no commit
        self.assertGreaterEqual(len(printing), 3)                           # the fix-commit checks and the report's list
        for command in printing:                                            # color.ui=always, log.showSignature=true
            with self.subTest(command=command):
                self.assertIn(" --no-color", command)
                self.assertIn(" --no-show-signature", command)

    def test_the_heavy_command_rules_reach_the_reviewer_and_the_fixer(self):
        runner = "/opt/hr/bin/herdr-review"
        values = {k: "v" for k in EXPECTED["reviewer.md"]}
        values["EXCLUSIVE_RULES"] = exclusive_rules(runner)
        reviewer = render_file(PROMPTS_DIR / "reviewer.md", values)
        texts = {"reviewer": reviewer}
        for kind in ("auto", "decision"):
            for scope in ("commits", "worktree"):
                texts[f"fixer-{kind} ({scope})"] = fixer_skeleton(kind, scope, "/run", runner)
        for name, text in texts.items():
            with self.subTest(name=name):
                self.assertIn("Run each one through `/opt/hr/bin/herdr-review exclusive -- <command> [args…]`", text)
                self.assertIn("`/opt/hr/bin/herdr-review exclusive -- sh -c 'npm ci && npm test'`", text)
                self.assertIn("a commit whose hooks build or test", text)
                self.assertIn("Exit code 75 with a `herdr-review exclusive: busy` line means the command did not run.", text)
                self.assertIn("never in a shell loop", text)
                self.assertIn("pass `--timeout <seconds>` before the `--`", text)
                self.assertIn("No server, container or watcher may outlive the call.", text)
                self.assertIn("Never run the command without it.", text)
                self.assertIn("give the call a timeout that covers the command and up to 60 s of waiting for the turn", text)
                self.assertIn("You may start the wrapper with your shell tool's own background mode, if it has one —"
                              " never with a shell `&` — and go on working while it runs. Before you write your result"
                              " and reply DONE, wait for every command you started, the wrapper's included, and read"
                              " its output. Never end your turn while one of your commands still runs.", text)
                self.assertNotIn("{", text)
        self.assertIn("## Heavy Commands", reviewer)
        self.assertIn("running the project's own tests — through the wrapper that Heavy Commands below describes — are fine", reviewer)
        self.assertIn("Do not give up a check you need because the queue is busy.", reviewer)
        for kind in ("auto", "decision"):
            text = texts[f"fixer-{kind} (commits)"]
            self.assertIn("## Heavy commands", text)
            self.assertIn("run them as the section Heavy commands below says", text)
            self.assertIn("Never skip the tests because the queue is busy", text)

    def test_the_orchestrator_judges_a_wrapped_command_by_the_command_and_refuses_an_unwrapped_heavy_one(self):
        text = render_orchestrator(RUNNER="/opt/hr/bin/herdr-review", RUN_DIR="/run")
        for phrase in (
            "a command run through `/opt/hr/bin/herdr-review exclusive -- <command>` → judge `<command>` by the rules below",
            "the wrapper itself writes only its queue files in the runs directory and the run's `runner.log`",
            "Run builds, tests, dependency installs, servers and containers through /opt/hr/bin/herdr-review exclusive -- <command>, as your prompt says.",
            "the project's own tests or build run through the wrapper",
            'so is `herdr-review exclusive` waiting for its turn or running its command; `/opt/hr/bin/herdr-review status --run "/run"` names who holds the build queue',
            "| Confirming a heavy command that a reviewer or the fixer runs without `/opt/hr/bin/herdr-review exclusive` | Refuse; point the agent at the wrapper. |",
        ):
            self.assertIn(phrase, text)

    def test_the_orchestrator_carries_a_stopped_build_queue_command_into_the_report(self):
        text = render_orchestrator(RUN_DIR="/run")
        rules = text[text.index("## Ground rules"):text.index("## Phase 1")]
        report = text[text.index("## Phase 6"):text.index("## Red flags")]
        self.assertIn("When the JSON of `run fail` or `run finish` carries `exclusive_stopped`, the runner stopped a command"
                      " of this run that held the build queue: note the value for the report (Phase 6).", rules)
        self.assertIn("**Очередь сборок**, если `run fail` или `run finish` вернули `exclusive_stopped`", report)
        self.assertIn("When its JSON carries `exclusive_stopped`, add it to the «Очередь сборок» bullet of `/run/report.md` now.",
                      report)

    def test_supervision_fragment_is_identical_in_orchestrator_and_design_caller(self):
        runner = "/opt/hr/bin/herdr-review"
        run_dir = "/run"
        checkin = 300
        orch = render_orchestrator(RUNNER=runner, RUN_DIR=run_dir, CHECKIN_SEC=checkin, FIXER_NAME="hr-fixer")
        caller_values = {k: "v" for k in EXPECTED["design-caller.md"]}
        caller_values.update(
            RUNNER=runner,
            RUN_DIR=run_dir,
            CHECKIN_SEC=checkin,
            SUPERVISION_RULES=supervision_rules(runner, run_dir, checkin),
        )
        caller = render_file(PROMPTS_DIR / "design-caller.md", caller_values)
        shared_safety_phrases = (
            # Claude MCP refusal
            'Claude Code\'s MCP approval dialog ("New MCP server found in this project" or "<N> new MCP servers found in this project") → never answer it, not even with Esc',
            f'{runner} run fail <name> --reason "MCP approval dialog" --run "{run_dir}"',
            # Claude --add-dir refusal
            'Claude Code\'s dialog for a directory passed with `--add-dir` ("Adding a new directory:" over "No, exit" / "Yes, add it") → never answer it',
            f'{runner} run fail <name> --reason "add-dir trust dialog" --run "{run_dir}"',
            # agy trust and login refusal
            "agy's trust dialog or login screen",
            "agy's trust dialog is never confirmed: see the agy rule below",
            f'{runner} run fail <name> --reason "agy trust dialog" --run "{run_dir}"',
            f'{runner} run fail <name> --reason "agy login screen" --run "{run_dir}"',
            # OpenCode Allow once / esc, never Always allow
            "confirm with `enter` while the cursor is on `Allow once`, where it starts",
            "refuse with `esc`, then `enter` if a `Reject permission` box opens",
            "Never select `Always allow`: OpenCode keeps it for this project in every later session",
            # agy never always allow
            'Never choose an "always allow" option: one of them is saved into the user\'s `settings.json`',
            # git worktree add refusal
            "`git worktree add` counts as a write into the repository, even with a path under the scratch directory",
            'Copy the repository with git clone, never with git worktree add.',
            # Codex startup-update rules
            "`codex_update_pending: true`",
            "Codex startup update did not finish within 600 seconds",
            "Update ran successfully! Please restart Codex.",
            "`codex_restart_pending: true`",
            # Grok background/queue rules
            "`N command(s) … still running`",
            "`N queued, Enter to send now`",
            "Never press Enter or any other key in such a tab — unless `run wait` reports the agent `blocked`",
            # Stuck-agent double-esc for OpenCode
            "(an OpenCode agent: two such calls, one right after the other — its first `esc` only arms the interrupt)",
            # Final collect after settled
            "When `wait` reports `settled: true`, run `collect` once more, whatever states the reviewers are in",
        )
        for phrase in shared_safety_phrases:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, orch)
                self.assertIn(phrase, caller)
        shared_fragment = supervision_rules(runner, run_dir, checkin)
        self.assertIn(shared_fragment, caller)
        for line in shared_fragment.splitlines():
            self.assertIn(line, orch)
        self.assertIn("       - the fixer:", orch)
        self.assertNotIn("       - the fixer:", caller)

    def test_design_reviewer_prompt_git_and_non_git_variants(self):
        base = {k: "v" for k in EXPECTED["design-reviewer.md"]}
        base.update(
            WORKDIR="/repo",
            REVIEWER="codex",
            DESIGN_REFERENCE="docs/design.md",
            PLAN_REFERENCE="docs/plan.md",
            CONTEXT_REFERENCE="(not provided)",
            NOTES="(not provided)",
            RESULT_PATH="/run/reviews/codex.md",
            SCRATCH_DIR="/run/scratch/codex",
            EXCLUSIVE_RULES="Run heavy commands via exclusive.",
            KIND_RULES="",
        )
        git_prompt = render_file(
            PROMPTS_DIR / "design-reviewer.md",
            {**base, "WORKSPACE_RULES": design_workspace_rules(True, "/repo", "/run/scratch/codex")},
        )
        non_git_prompt = render_file(
            PROMPTS_DIR / "design-reviewer.md",
            {**base, "WORKSPACE_RULES": design_workspace_rules(False, "/repo", "/run/scratch/codex")},
        )
        for name, text in (("git", git_prompt), ("non-git", non_git_prompt)):
            with self.subTest(variant=name):
                for heading in ("### Strengths", "### Critical Issues", "### Important Issues", "### Minor Issues", "### Assessment"):
                    self.assertIn(heading, text)
                self.assertIn("**Ready to proceed:** [Yes / No / With fixes]", text)
                self.assertIn("**Reasoning:** [1-2 sentences explaining the verdict]", text)
                self.assertIn("Do NOT modify, move, or delete", text)
                self.assertIn("/run/scratch/codex", text)
                self.assertIn("Do NOT ask questions", text)
                self.assertIn("DONE", text)
                self.assertNotIn("{", text)
        self.assertIn('git clone "/repo" "/run/scratch/codex/repo"', git_prompt)
        self.assertIn("git worktree add", git_prompt)
        self.assertNotIn("git clone", non_git_prompt)
        self.assertNotIn("git diff", non_git_prompt)

        # check_review_file must reject unedited design-reviewer.md Assessment placeholders
        with tempfile.TemporaryDirectory() as tmp:
            review = Path(tmp) / "codex.md"
            review.write_text(
                "### Strengths\nClear scope.\n"
                "### Critical Issues\nNone.\n"
                "### Important Issues\nNone.\n"
                "### Minor Issues\nNone.\n"
                "### Assessment\n\n"
                "**Ready to proceed:** [Yes / No / With fixes]\n\n"
                "**Reasoning:** [1-2 sentences explaining the verdict]\n",
                encoding="utf-8",
            )
            ok, why = check_review_file(review, template_name="design-reviewer.md")
            self.assertFalse(ok)
            self.assertIn("### Assessment", why)

            review.write_text(
                "### Strengths\nClear scope.\n"
                "### Critical Issues\nNone.\n"
                "### Important Issues\nNone.\n"
                "### Minor Issues\nNone.\n"
                "### Assessment\n\n"
                "**Ready to proceed:** Yes\n\n"
                "**Reasoning:** All interfaces and failure modes match the codebase.\n",
                encoding="utf-8",
            )
            self.assertEqual(check_review_file(review, template_name="design-reviewer.md"), (True, ""))

    def test_design_caller_prompt_has_per_host_wait_rules_and_triage_protocol(self):
        runner = "/opt/hr/bin/herdr-review"
        run_dir = "/run"
        values = {
            "RUN_ID": "dr01",
            "RUN_DIR": run_dir,
            "RUNNER": runner,
            "WORKDIR": "/repo",
            "IS_GIT": "true",
            "DOCS_BLOCK": "- design: `/repo/docs/design.md` (original)",
            "REVIEWERS": "  - `dr01-codex` — profile `codex`",
            "AUTODECIDE": "false",
            "CHECKIN_SEC": 300,
            "SUPERVISION_RULES": supervision_rules(runner, run_dir, 300),
        }
        text = render_file(PROMPTS_DIR / "design-caller.md", values)
        for phrase in (
            # Per-host wait rules
            "Claude Code", "OpenCode", "--checkin",
            "BypassSandbox", "background", "timer",
            "Codex", "socket",
            # Runner commands
            f'{runner} run start-reviewers --run "{run_dir}"',
            f'{runner} run reviews --run "{run_dir}"',
            f'{runner} run phase aggregating --run "{run_dir}"',
            f'{runner} run phase disputed --run "{run_dir}"',
            f'{runner} run autodecide --run "{run_dir}"',
            f'{runner} run finish',
            "do not add quotes around",
            "`agy`'s trust or login screens",
            "--report-file",
            # Drift & triage & disputed
            "drift",
            "non-blocking",
            "Deduplicate",
            "AUTO", "DISMISSED", "DISPUTED",
            "original", "staged",
            "Never run `git add` or `git commit` automatically — leave committing to the user.",
            "one at a time",
            "--sound request",
            "Плюсы", "Минусы", "Рекомендация",
            "Проверка решения", "под вопросом",
            "/herdr-review:auto-decide",
        ):
            self.assertIn(phrase, text)
        self.assertNotIn("{", text)

    def test_delegate_prompt_enforces_superpowers_gate_workspace_ledger_and_stop_boundary(self):
        runner = "/opt/hr/bin/herdr-review"
        run_dir = "/run"
        values = {
            "RUN_ID": "dl01",
            "RUN_DIR": run_dir,
            "RUNNER": runner,
            "WORKDIR": "/repo",
            "BRANCH": "feat/x",
            "PROFILE": "codex",
            "AGENT_NAME": "dl01-codex",
            "MODE": "subagent",
            "SKILL_NAME": "superpowers:subagent-driven-development",
            "SKILL_BARE_NAME": "subagent-driven-development",
            "SUBAGENT_GATE_RULE": "In `subagent` mode you must ALSO have a live subagent dispatch tool; never silently degrade to inline `executing-plans`.",
            "PLAN_CANONICAL": "/external/plan.md",
            "PLAN_FALLBACK": "/run/docs/plan.md (read fallback only if sandbox blocks the canonical path)",
            "DESIGN_REFERENCE": "/repo/docs/design.md",
            "CONTEXT_REFERENCE": "/run/docs/context.md",
            "INSTRUCTIONS_REFERENCE": "(not provided)",
            "KIND_RULES": kind_rules("codex", "delegate", runner),
        }
        text = render_file(PROMPTS_DIR / "delegate.md", values)
        for phrase in (
            # Superpowers availability gate (namespaced & bare) + subagent check + zero fallback + run fail
            "superpowers:subagent-driven-development",
            "subagent-driven-development",
            "never silently degrade",
            "Do NOT implement any part of the plan",
            f'{runner} run fail dl01-codex --reason "superpowers unavailable: superpowers:subagent-driven-development" --run "{run_dir}"',
            "do NOT call `run notify --sound request`",
            # Workspace declaration skipping using-git-worktrees
            "/repo", "feat/x",
            "superpowers:using-git-worktrees",
            # Canonical plan path + fallback
            "/external/plan.md",
            "/run/docs/plan.md",
            # Stop boundary before finishing-a-development-branch + run finish + run phase clear
            "superpowers:finishing-a-development-branch",
            "git rm", "docs/superpowers/",
            "`run phase`",
            f'{runner} run phase delegated --run "{run_dir}"',
            f'{runner} run finish --run "{run_dir}"',
        ):
            self.assertIn(phrase, text)
        self.assertNotIn("{", text)

        native_text = render_file(PROMPTS_DIR / "delegate.md", {
            **values,
            "MODE": "native",
            "SKILL_NAME": "superpowers:executing-plans",
            "SKILL_BARE_NAME": "executing-plans",
            "SUBAGENT_GATE_RULE": "In `native` mode, subagent dispatch is not required — only the required skill must be available.",
            "KIND_RULES": "",
        })
        self.assertIn("superpowers:executing-plans", native_text)
        self.assertIn("executing-plans", native_text)
        self.assertIn(f'{runner} run fail dl01-codex --reason "superpowers unavailable: superpowers:executing-plans" --run "{run_dir}"', native_text)
        self.assertNotIn("{", native_text)

    def test_delegate_prompt_writes_report_before_finish_with_non_blocking_fallback(self):
        runner = "/opt/hr/bin/herdr-review"
        run_dir = "/run"
        values = {
            "RUN_ID": "dl01",
            "RUN_DIR": run_dir,
            "RUNNER": runner,
            "WORKDIR": "/repo",
            "BRANCH": "feat/x",
            "PROFILE": "codex",
            "AGENT_NAME": "dl01-codex",
            "MODE": "subagent",
            "SKILL_NAME": "superpowers:subagent-driven-development",
            "SKILL_BARE_NAME": "subagent-driven-development",
            "SUBAGENT_GATE_RULE": "In `subagent` mode you must ALSO verify that a live subagent dispatch tool is available.",
            "PLAN_CANONICAL": "/repo/plan.md",
            "PLAN_FALLBACK": "(none)",
            "DESIGN_REFERENCE": "(not provided)",
            "CONTEXT_REFERENCE": "(not provided)",
            "INSTRUCTIONS_REFERENCE": "(not provided)",
            "KIND_RULES": "",
        }
        text = render_file(PROMPTS_DIR / "delegate.md", values)
        section5 = text[text.index("## 5. Completion Boundary"):]
        report_path = f"{run_dir}/report.md"
        finish_cmd = f'{runner} run finish --run "{run_dir}"'

        self.assertIn(report_path, section5)
        self.assertIn(finish_cmd, section5)
        # report.md instruction must come BEFORE run finish
        self.assertLess(section5.index(report_path), section5.index(finish_cmd))

        # Required Russian summary sections for report.md
        for heading in (
            "Выполнено",
            "Коммиты",
            "Проверки",
            "Решения и замечания",
            "Незакоммиченные файлы",
        ):
            self.assertIn(heading, section5)

        # Explicit non-blocking fallback if writing report.md fails or is blocked
        self.assertRegex(
            section5,
            rf"(?is)if writing `{re.escape(report_path)}` fails or is blocked.*do NOT stop.*still run `{re.escape(finish_cmd)}`.*print.*summary in this tab",
        )
        self.assertNotIn("{", text)

    def test_runner_with_spaces_is_single_quoted_safely_in_prompts_and_herdr_agent_prompt(self):
        self.assertEqual(runner_cmd("/opt/hr/bin/herdr-review"), "/opt/hr/bin/herdr-review")
        tricky_paths = (
            "/opt/my hr/bin/herdr-review",
            "/opt/a)b/herdr-review",
            "/opt/$x/herdr-review",
            "/opt/a'b/herdr-review",
            '/opt/a"b/herdr-review',
            "/opt/a\\b/herdr-review",
        )
        for runner in tricky_paths:
            with self.subTest(runner=runner):
                quoted = runner_cmd(runner)
                sup = supervision_rules(runner, "/my runs/r1", 300)
                self.assertIn(f'{quoted} run start-reviewers --run "/my runs/r1"', sup)
                # Parse and evaluate the double-quoted herdr agent prompt command from supervise-reviewers.md:26 in bash.
                match = re.search(r'`(herdr agent prompt <name> "Run builds,[^`]+)`', sup)
                self.assertIsNotNone(match)
                cmd = match.group(1)
                eval_cmd = cmd.replace("herdr agent prompt <name> ", "printf '%s' ", 1)
                done = subprocess.run(
                    ["bash", "-c", eval_cmd],
                    env={**os.environ, "x": "EXPANDED"},
                    capture_output=True, text=True, check=True,
                )
                inner_match = re.search(r"through (.+) exclusive -- <command>, as your prompt says\.$", done.stdout)
                self.assertIsNotNone(inner_match, done.stdout)
                self.assertEqual(shlex.split(inner_match.group(1)), [runner])

                self.assertIn(f"`{quoted} exclusive -- <command> [args…]`", exclusive_rules(runner))
                self.assertIn(f"`{quoted} …`", kind_rules("agy", "orchestrator", runner))
                orch = render_orchestrator(RUNNER=runner, RUN_DIR="/my runs/r1")
                self.assertIn(f'`{quoted} run finish --commits <hash1>,<hash2> --run "/my runs/r1"`', orch)
                for kind in ("auto", "decision"):
                    text = fixer_skeleton(kind, "commits", "/my runs/r1", runner)
                    commit_cmds = re.findall(r"`([^`]*git commit --only -F [^`]*)`", text)
                    self.assertEqual(len(commit_cmds), 1)
                    self.assertEqual(shlex.split(commit_cmds[0])[:6], [runner, "exclusive", "--", "git", "commit", "--only"])


# a global config under which a plain `git diff HEAD | git apply` fails
HOSTILE_GIT_CONFIG = (
    "[color]\n\tui = always\n"
    "[diff]\n\texternal = echo external diff\n\tnoprefix = true\n"
    "[apply]\n\twhitespace = error\n"
)


class AgyRulesTest(unittest.TestCase):
    def test_other_kinds_get_no_block(self):
        for kind in ("claude", "codex", "grok", "gemini", "opencode"):
            for role in ("reviewer", "fixer", "orchestrator"):
                self.assertEqual(kind_rules(kind, role, "/r/herdr-review"), "")

    def test_the_workers_block(self):
        for role in ("reviewer", "fixer"):
            with self.subTest(role=role):
                text = kind_rules("agy", role, "/opt/hr/bin/herdr-review")
                self.assertTrue(text.startswith("\n\n## Antigravity CLI\n"))
                for phrase in ("set `BypassSandbox` to true for `/opt/hr/bin/herdr-review exclusive …`",
                               "Set no timer to poll it.", "reply DONE only after every command you started has ended",
                               "read the repository's `CLAUDE.md` files", "`.claude/rules/`"):
                    self.assertIn(phrase, text)
                self.assertNotIn("{", text)

    def test_only_the_fixer_is_told_to_stage_and_commit_outside_the_sandbox(self):
        # a reviewer never runs `git add` or `git commit` (reviewer.md), and the sandbox's read-only `.git` backs that up
        reviewer = kind_rules("agy", "reviewer", "/opt/hr/bin/herdr-review")
        fixer = kind_rules("agy", "fixer", "/opt/hr/bin/herdr-review")
        self.assertIn("set `BypassSandbox` to true for `/opt/hr/bin/herdr-review exclusive …`, and any command", reviewer)
        self.assertNotIn("git add", reviewer)
        self.assertNotIn("git commit", reviewer)
        self.assertIn("set `BypassSandbox` to true for `/opt/hr/bin/herdr-review exclusive …`, `git add`, `git commit`,"
                      " and any command", fixer)

    def test_the_orchestrators_block(self):
        text = kind_rules("agy", "orchestrator", "/opt/hr/bin/herdr-review")
        for phrase in ("Run every `/opt/hr/bin/herdr-review …` and `herdr …` command with `BypassSandbox` set to true.",
                       "Any `/opt/hr/bin/herdr-review …` command may move to the background: `run wait` always does,"
                       " and `run start-reviewers`, `run start-fixer`, `run collect` or `run prompt` may when they take"
                       " longer. Then end your turn: you are woken when it ends.",
                       "start no other `/opt/hr/bin/herdr-review …` command while one runs in the background"):
            self.assertIn(phrase, text)

    def test_the_orchestrator_runs_its_commands_as_written(self):
        # agy's docs: quoting the executable, a redirection or a command or process substitution turns off prefix
        # matching for the whole command line, so the session's allow rules no longer match it
        text = kind_rules("agy", "orchestrator", "/opt/hr/bin/herdr-review")
        self.assertIn("Run them as written: do not add quotes around `/opt/hr/bin/herdr-review`, no redirection (`2>&1`, `>`, `<`),"
                      " no `$(…)`, backticks or `<(…)` — they turn off agy's prefix rules, and auto mode would then ask"
                      " with nobody to answer.", text)

    def test_the_orchestrator_does_not_stop_after_a_message_or_a_sandboxed_failure(self):
        # Seen live: an agy orchestrator printed its Phase 3 table, called nothing, and the run stopped there.
        text = kind_rules("agy", "orchestrator", "/opt/hr/bin/herdr-review")
        for phrase in ("A reply without a tool call ends your turn",
                       "Until Phase 6 is done, end your turn only while a `/opt/hr/bin/herdr-review …` command runs in"
                       " the background or when a question waits for the user",
                       "Print the Phase 3 table and call the next command in the same reply",
                       "command that failed without `BypassSandbox` proves nothing"):
            self.assertIn(phrase, text)

    def test_only_an_agy_fixers_skeleton_carries_the_block(self):
        args = ("auto", "commits", "/run", "/opt/hr/bin/herdr-review")
        self.assertIn("## Antigravity CLI", fixer_skeleton(*args, agent_kind="agy"))
        self.assertIn("`git add`, `git commit`, and any command", fixer_skeleton(*args, agent_kind="agy"))
        self.assertEqual(fixer_skeleton(*args), fixer_skeleton(*args, agent_kind="codex"))
        self.assertNotIn("Antigravity", fixer_skeleton(*args))

    def test_the_orchestrator_knows_a_held_prompt_was_not_sent(self):
        # `run prompt` sends nothing while an agy agent waits on a dialog: the fixer would never get its task
        text = render_orchestrator()
        rules = text[text.index("## Ground rules"):text.index("## Phase 1")]
        self.assertIn("When the JSON of `run prompt` carries `held`, nothing was sent: the agent waits on an agy dialog."
                      " Handle it as `blocked` in Phase 2, then run the same `run prompt` again — for the fixer, with the"
                      " same `--file`.", rules)

    def test_the_orchestrator_knows_agys_dialogs(self):
        text = render_orchestrator(KIND_RULES="", RUNNER="/opt/hr/bin/herdr-review", RUN_DIR="/run")
        for phrase in (
            "Antigravity's (agy) dialogs are known by their question and by the key hint that starts `↑/↓ Navigate`",
            "`Allow creation of this file?`", 'Never choose an "always allow" option',
            '`/opt/hr/bin/herdr-review run fail <name> --reason "agy trust dialog" --run "/run"`',
            '`/opt/hr/bin/herdr-review run fail <name> --reason "agy login screen" --run "/run"`',
            "agy's trust dialog or login screen",
            # agy's trust dialog shows "Yes, I trust this folder" too, and confirming it saves the answer into ~/.gemini
            "a trust dialog of Claude Code, Codex or Grok → confirm it with `herdr agent send-keys <name> …`",
            "Grok — `y`. agy's trust dialog is never confirmed: see the agy rule below;",
            "or agy's own background task",
            "| Answering agy's trust dialog or login screen | `run fail` that agent with the reason. |",
            "| Choosing an \"always allow\" option in agy's dialog | `enter` on the first option, or move to `No` first. |",
        ):
            self.assertIn(phrase, text)

    def test_delegate_kind_rules_for_agy_and_codex(self):
        runner = "/opt/hr/bin/herdr-review"
        agy_text = kind_rules("agy", "delegate", runner)
        self.assertTrue(agy_text.startswith("\n\n## Antigravity CLI\n"))
        for phrase in (
            "BypassSandbox",
            f"`{runner} …`",
            f"do not add quotes around `{runner}`",
            "git add",
            "git commit",
            "herdr",
            "$(…)",
            "CLAUDE.md",
            ".claude/rules/",
            "subagent",
        ):
            self.assertIn(phrase, agy_text)
        # Mandatory propagation of BypassSandbox and CLAUDE.md into every subagent brief
        self.assertRegex(agy_text, r"(?is)subagent.*BypassSandbox.*CLAUDE\.md|subagent.*CLAUDE\.md.*BypassSandbox")
        self.assertNotIn("{", agy_text)

        codex_text = kind_rules("codex", "delegate", runner)
        self.assertTrue(codex_text.startswith("\n\n## Codex CLI\n"))
        self.assertIn(f"{runner} run", codex_text)
        self.assertIn("`run phase`", codex_text)
        self.assertRegex(codex_text, r"(?i)escalat|outside.*sandbox")
        self.assertIn("socket", codex_text)
        self.assertNotIn("{", codex_text)

        for other in ("claude", "grok", "gemini", "opencode"):
            with self.subTest(kind=other):
                self.assertEqual(kind_rules(other, "delegate", runner), "")


def tree_files(top: Path) -> dict[str, tuple[bool, bytes]]:
    """Every file under <top> but `.git`, a directory in a clone and a file in a linked worktree: whether it is
    executable, and its bytes."""
    return {
        path.relative_to(top).as_posix(): (bool(path.stat().st_mode & stat.S_IXUSR), path.read_bytes())
        for path in top.rglob("*")
        if path.relative_to(top).parts[0] != ".git" and path.is_file()
    }


class ReviewerCopyCommandsTest(unittest.TestCase):
    """The reviewer's copy commands as the rendered prompt gives them, run in bash: the source is a linked worktree,
    both paths hold a space, and the global config breaks a plain `git diff HEAD | git apply`."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "gitconfig").write_text(HOSTILE_GIT_CONFIG)
        # neither the owner's git config nor a GIT_* variable of the caller reaches git
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(HOME=str(self.root), GIT_CONFIG_GLOBAL=str(self.root / "gitconfig"), GIT_CONFIG_NOSYSTEM="1")
        main = self.root / "main repo"
        main.mkdir()
        self.git(main, "init", "-q", "-b", "master")
        self.git(main, "config", "user.email", "t@example.com")
        self.git(main, "config", "user.name", "T")
        (main / "notes.txt").write_text("one\n")
        (main / "image.bin").write_bytes(bytes(range(256)))
        (main / "old.txt").write_text("old\n")
        self.git(main, "add", "notes.txt", "image.bin", "old.txt")
        self.git(main, "commit", "-q", "-m", "init")
        self.source = self.root / "my worktree"                  # a linked worktree, on a branch with its own commit
        self.git(main, "worktree", "add", "-q", "-b", "feat", str(self.source))
        (self.source / "feat.txt").write_text("feat\n")
        self.git(self.source, "add", "feat.txt")
        self.git(self.source, "commit", "-q", "-m", "feat")
        (self.source / "untracked.txt").write_text("not in git\n")

    def git(self, repo: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(repo), *args], env=self.env, check=True, capture_output=True)

    def bash(self, command: str) -> None:
        # pipefail: with --allow-empty, `git apply` alone would pass a failed `git diff` off as an empty patch
        done = subprocess.run(["bash", "-o", "pipefail", "-c", command], cwd=self.root, env=self.env,
                              capture_output=True, text=True, errors="replace")
        self.assertEqual(done.returncode, 0, f"{command}\n{done.stdout}{done.stderr}")

    def copy_the_source(self) -> Path:
        """Copy the source with the commands of the rendered prompt, then copy its untracked file over."""
        scratch = self.root / "scratch dir"
        scratch.mkdir()
        values = {k: "v" for k in EXPECTED["reviewer.md"]}
        values.update(REPO=str(self.source), SCRATCH_DIR=str(scratch))
        reviewer = render_file(PROMPTS_DIR / "reviewer.md", values)
        clone = re.search(r"Copy the repository with `([^`]+)`", reviewer)
        patch = re.search(r"bring it along with `([^`]+)`", reviewer)
        self.assertIsNotNone(clone)
        self.assertIsNotNone(patch)
        self.bash(clone.group(1))
        self.bash(patch.group(1))
        shutil.copy2(self.source / "untracked.txt", scratch / "repo" / "untracked.txt")
        return scratch / "repo"

    def test_a_reviewers_copy_of_a_linked_worktree_equals_it(self):
        (self.source / "notes.txt").write_text("one\ntrailing spaces   \n")       # unstaged; apply.whitespace=error
        (self.source / "image.bin").write_bytes(bytes(reversed(range(256))))
        self.git(self.source, "add", "image.bin")                                   # staged, binary
        (self.source / "old.txt").unlink()
        copy = self.copy_the_source()
        source = tree_files(self.source)
        self.assertEqual(sorted(source), ["feat.txt", "image.bin", "notes.txt", "untracked.txt"])
        self.assertEqual(tree_files(copy), source)

    def test_the_patch_step_passes_when_only_untracked_files_are_uncommitted(self):
        copy = self.copy_the_source()                                              # `git diff HEAD` prints nothing
        self.assertEqual(tree_files(copy), tree_files(self.source))


if __name__ == "__main__":
    unittest.main()
