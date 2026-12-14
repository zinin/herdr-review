import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from herdr_review import PACKAGE_ROOT, __version__

AGY_SCHEMA = "https://antigravity.google/schemas/v1/plugin.json"
EXPECTED_SKILLS = ["auto-decide", "delegate", "design-review", "done", "review"]
EXPECTED_SUGGESTED_PROMPTS = [
    "/herdr-review:review default",
    "/herdr-review:design-review",
    "/herdr-review:delegate",
]
SHARED_FIELDS = ("name", "displayName", "version", "description", "author", "repository", "license", "keywords")
AGY_SKILL_MAX_BYTES = 24_000


def stage_plugin_snapshot(dest: Path) -> Path:
    """Copy tracked working-tree files plus live .antigravity-plugin/ and skills/ into dest."""
    rels: set[Path] = set()
    if (PACKAGE_ROOT / ".git").exists():
        out = subprocess.check_output(["git", "ls-files", "-z"], cwd=PACKAGE_ROOT)
        rels.update(Path(p.decode("utf-8")) for p in out.split(b"\x00") if p)
    for sub in (".antigravity-plugin", "skills"):
        root = PACKAGE_ROOT / sub
        if root.is_dir():
            for p in root.rglob("*"):
                if p.is_file() and "__pycache__" not in p.parts:
                    rels.add(p.relative_to(PACKAGE_ROOT))
    for rel in sorted(rels):
        src = PACKAGE_ROOT / rel
        if src.is_file():
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
    return dest


class ManifestTest(unittest.TestCase):
    def test_plugin_layout_has_native_manifest_and_no_unwanted_root_files(self):
        self.assertTrue((PACKAGE_ROOT / ".antigravity-plugin" / "plugin.json").is_file())
        self.assertFalse((PACKAGE_ROOT / "plugin.json").exists())
        self.assertFalse((PACKAGE_ROOT / "hooks.json").exists())
        self.assertFalse((PACKAGE_ROOT / "rules").exists(), "no plugin rules: agy would load them into unrelated sessions")

    def test_manifest_schema_and_three_way_parity(self):
        agy = json.loads((PACKAGE_ROOT / ".antigravity-plugin" / "plugin.json").read_text(encoding="utf-8"))
        claude = json.loads((PACKAGE_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(agy.get("$schema"), AGY_SCHEMA)
        self.assertEqual(agy.get("version"), __version__)
        self.assertEqual(claude.get("version"), __version__)
        for field in SHARED_FIELDS:
            self.assertTrue(agy.get(field), f"missing or empty field: {field}")
            self.assertEqual(agy.get(field), claude.get(field), f"mismatch on {field}")
        self.assertIn("agent-skills", agy["keywords"])
        self.assertIn("antigravity", agy["keywords"])
        prompts = agy.get("suggestedPrompts")
        self.assertIsInstance(prompts, list)
        self.assertTrue(prompts and all(isinstance(p, str) and p.strip() for p in prompts))
        self.assertLessEqual(len(prompts), 3, "agy shows at most 3 suggestedPrompts and warns about the rest")
        self.assertEqual(prompts, EXPECTED_SUGGESTED_PROMPTS)

    def test_runner_executable_and_skill_frontmatter_and_size(self):
        runner = PACKAGE_ROOT / "bin" / "herdr-review"
        self.assertTrue(runner.is_file())
        self.assertTrue(os.access(runner, os.X_OK), "bin/herdr-review must be executable")
        actual_skills = sorted(p.name for p in (PACKAGE_ROOT / "skills").iterdir() if p.is_dir())
        self.assertEqual(actual_skills, EXPECTED_SKILLS)
        for skill in EXPECTED_SKILLS:
            text = (PACKAGE_ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
            m = re.match(r"^---\n(.*?)\n---\n(.*)", text, re.S)
            self.assertIsNotNone(m, f"{skill}: missing YAML frontmatter")
            fm, body = m.group(1), m.group(2)
            meta = yaml.safe_load(fm)
            self.assertIsInstance(meta, dict, f"{skill}: frontmatter must be a YAML mapping")
            self.assertEqual(meta.get("name"), skill)
            description = meta.get("description")
            self.assertTrue(isinstance(description, str) and description.strip(), f"{skill}: description must be a non-empty string")
            self.assertLess(len(body.encode("utf-8")), AGY_SKILL_MAX_BYTES)


class AgyValidateTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("agy"), "agy binary not on PATH")
    def test_agy_plugin_validate_strict_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = stage_plugin_snapshot(Path(tmp)) if (PACKAGE_ROOT / ".git").exists() else PACKAGE_ROOT
            proc = subprocess.run(
                ["agy", "plugin", "validate", "--strict", "--json", str(snap)],
                capture_output=True, text=True, check=False, timeout=120,
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data.get("manifest"), ".antigravity-plugin/plugin.json")
        self.assertEqual(data.get("name"), "herdr-review")
        comp = data.get("components") or {}
        self.assertEqual(comp.get("skills"), 5)
        self.assertEqual(comp.get("hooks"), 0)
        bad = [f for f in data.get("findings") or [] if f.get("severity") in ("error", "warning")]
        self.assertEqual(bad, [])


class SkillAgyContractTest(unittest.TestCase):
    def _read(self, skill: str) -> str:
        return (PACKAGE_ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")

    def _bash_blocks(self, text: str) -> list[str]:
        return re.findall(r"```bash\n(.*?)```", text, re.S)

    def _section(self, text: str, heading: str) -> str:
        m = re.search(rf"(?ms)^{re.escape(heading)}\n(.*?)(?=^## |\Z)", text)
        self.assertIsNotNone(m, f"missing section: {heading}")
        return m.group(1)

    def test_review_skill_supports_agy_host(self):
        text = self._read("review")
        self.assertIn("ask_question", text)
        self.assertIn("BypassSandbox", text)
        self.assertIn("Available skills", text)
        self.assertNotIn("$HR", text)
        self.assertRegex(text, r"(?i)background.*wait|wait.*background|completion notification")
        # Keep existing agy orchestrator safety guard intact.
        self.assertIn("never send an agy orchestrator a prompt with `herdr agent prompt`", text)
        # Use the question tool for all four questions and scope 4-option pagination to capped hosts.
        self.assertRegex(text, r"(?i)all four questions")
        self.assertRegex(text, r"(?i)caps?\s+options|limits?\s+options|4-option limit")
        # A single profile leaves nothing to choose; question tools need at least two options.
        self.assertRegex(text, r"(?i)single profile")

    def test_review_skill_cross_links_done_and_preserves_close(self):
        text = self._read("review")
        m = re.search(r"(?ms)^## 7\. Later\n(.*?)(?=^## |\Z)", text)
        self.assertIsNotNone(m, "review skill must have a '## 7. Later' section")
        later = m.group(1)
        self.assertIn("/herdr-review:done", later)
        self.assertIn("<runner> close --run latest", later)

    def test_auto_decide_skill_supports_agy_host(self):
        text = self._read("auto-decide")
        self.assertIn("BypassSandbox", text)
        self.assertIn("Available skills", text)
        self.assertNotIn("$HR", text)
        self.assertNotIn("${HERDR_REVIEW_RUN:-latest}", text)
        self.assertRegex(text, r"(?i)background.*wait|wait.*background|completion notification")
        # Keep existing v0.7.0 agy dialog guard intact (also asserted by test_runner_collect.py).
        self.assertIn('`"orchestrator_confirm": true`', text)

    def test_auto_decide_skill_targets_review_kind(self):
        text = self._read("auto-decide")
        self.assertIn("status --kind review --json", text)

    def test_design_review_skill_contract(self):
        text = self._read("design-review")
        m = re.match(r"^---\n.*?\n---\n(.*)", text, re.S)
        self.assertIsNotNone(m)
        self.assertLess(len(m.group(1).encode("utf-8")), AGY_SKILL_MAX_BYTES)
        self.assertIn("ask_question", text)
        self.assertIn("BypassSandbox", text)
        self.assertIn("Available skills", text)
        self.assertIn("realpath", text)
        self.assertRegex(text, r"(?i)symlink")
        self.assertNotIn("$HR", text)
        self.assertIn("--draft-file", text)
        self.assertIn("--context-file", text)
        self.assertIn("--notes-file", text)
        self.assertIn("--report-file", text)
        self.assertIn("Только дизайн", text)
        self.assertIn("Дизайн и план", text)
        self.assertIn("Только план", text)
        self.assertIn("run caller", text)
        self.assertIn("run reviews", text)
        self.assertIn("run start-reviewers", text)
        self.assertIn("run wait", text)
        self.assertIn("run collect", text)
        self.assertIn("run autodecide", text)
        self.assertIn("run finish", text)
        self.assertIn("--kind design-review", text)
        self.assertIn("/herdr-review:auto-decide", text)
        self.assertRegex(text, r"(?i)single profile")
        self.assertRegex(text, r"(?i)background.*wait|wait.*background|completion notification")
        for block in self._bash_blocks(text):
            self.assertNotIn("$(", block)
            self.assertNotIn("`", block)
            self.assertNotIn("$HR", block)
            bare = re.sub(r"<[\w.]+>", "", block)
            self.assertNotRegex(bare, r"[<>]")

    def test_delegate_skill_contract(self):
        text = self._read("delegate")
        m = re.match(r"^---\n.*?\n---\n(.*)", text, re.S)
        self.assertIsNotNone(m)
        self.assertLess(len(m.group(1).encode("utf-8")), AGY_SKILL_MAX_BYTES)
        self.assertIn("ask_question", text)
        self.assertIn("BypassSandbox", text)
        self.assertIn("Available skills", text)
        self.assertIn("realpath", text)
        self.assertRegex(text, r"(?i)symlink")
        self.assertNotIn("$HR", text)
        self.assertIn("subagent", text)
        self.assertIn("native", text)
        self.assertIn("superpowers:subagent-driven-development", text)
        self.assertIn("superpowers:executing-plans", text)
        self.assertRegex(text, r"(?i)default branch|master.*main|origin/HEAD")
        self.assertIn("--context-file", text)
        self.assertIn("--instructions-file", text)
        self.assertIn("--kind delegate", text)
        self.assertIn("run finish", text)
        self.assertIn("herdr agent read", text)
        self.assertIn("--source visible", text)
        self.assertRegex(text, r"(?i)never.*herdr agent prompt.*agy|agy.*never.*herdr agent prompt")
        self.assertRegex(text, r"(?i)single profile")
        self.assertRegex(text, r"(?i)background.*wait|wait.*background|completion notification")
        for block in self._bash_blocks(text):
            self.assertNotIn("$(", block)
            self.assertNotIn("`", block)
            self.assertNotIn("$HR", block)
            bare = re.sub(r"<[\w.]+>", "", block)
            self.assertNotRegex(bare, r"[<>]")

    def test_done_skill_contract(self):
        text = self._read("done")
        m = re.match(r"^---\n(.*?)\n---\n(.*)", text, re.S)
        self.assertIsNotNone(m, "done: missing YAML frontmatter")
        meta = yaml.safe_load(m.group(1))
        self.assertIsInstance(meta, dict)
        self.assertEqual(meta.get("name"), "done")
        description = meta.get("description") or ""
        self.assertTrue(isinstance(description, str) and description.strip())
        self.assertLess(len(m.group(2).encode("utf-8")), AGY_SKILL_MAX_BYTES)
        # Frontmatter distinguishes tab-only closing (herdr-review close / review skill) from /herdr-review:done.
        self.assertIn("/herdr-review:done", description)
        self.assertIn("herdr-review close", description)
        self.assertRegex(description, r"(?i)review\s+skill")
        self.assertRegex(description, r"(?i)only\s+close|without\s+audit")
        self.assertIn("HERDR_ENV=1", description)
        # Host & sandbox conventions.
        self.assertIn("BypassSandbox", text)
        self.assertIn("Available skills", text)
        self.assertIn("realpath", text)
        self.assertRegex(text, r"(?i)symlink")
        self.assertNotIn("$HR", text)
        self.assertNotIn('"<runner>"', text)
        # CLI report & close calls.
        self.assertIn("<runner> report --kind review --json", text)
        self.assertIn('<runner> report --run "<run_dir>"', text)
        self.assertIn("--artifact issues", text)
        self.assertIn("--artifact decisions", text)
        self.assertIn("--artifact fix-reports", text)
        self.assertIn("--artifact fix-tasks", text)
        self.assertIn("--artifact plan", text)
        self.assertIn("--review", text)
        self.assertIn('<runner> close --run "<run_dir>" --json', text)
        # No direct herdr scrollback dependency.
        self.assertNotIn("herdr agent read", text)
        self.assertNotIn("herdr pane read", text)
        # Phase & close safety guards.
        self.assertIn("finished", text)
        self.assertIn("aborted", text)
        self.assertRegex(text, r"(?i)starting.*reviewing.*aggregating.*fixing.*disputed.*do\s+not\s+call\s+`?close`?")
        self.assertRegex(text, r'(?i)aborted.*do\s+not\s+call\s+`?close`?.*<runner> close --run "<run_dir>"')
        self.assertNotIn("--run <run_dir>", text)
        self.assertRegex(text, r"(?i)closed_at.*skip\s+`?close`?")
        self.assertRegex(text, r"(?i)no-close.*keep-open.*skip\s+`?close`?")
        self.assertRegex(text, r"(?i)never\s+pass\s+`?--force`?|never\s+use\s+`?--force`?")
        # Post-run-finish notification race handling.
        self.assertIn("finished_at", text)
        self.assertIn("artifacts.report", text)
        self.assertRegex(text, r"(?i)re-?check.*once|once.*re-?check")
        # Git audit discipline, scope/attribution safeguards, lost-context fallback, and read-only guard.
        self.assertIn('git -C "<repo>"', text)
        self.assertIn('git -C "<repo>" diff HEAD --stat', text)
        self.assertIn('git -C "<repo>" diff HEAD -- <paths>', text)
        self.assertNotIn('git -C "<repo>" diff --stat', text)
        self.assertNotIn('git -C "<repo>" diff -- <paths>', text)
        self.assertRegex(text, r"(?i)untracked.*\?\?.*read.*<repo>")
        self.assertIn("после прогона (не фиксер)", text)
        self.assertIn("другие коммиты за время прогона (не фиксер)", text)
        self.assertRegex(text, r"(?is)cross-check.*fix-reports.*before\s+attributing")
        self.assertRegex(text, r"(?is)no\s+fixer(?:-attributed)?\s+commit\s+touched\s+any\s+path\s+in\s+`?uncommitted_paths`?")
        self.assertIn("uncommitted_paths", text)
        self.assertIn("worktree", text)
        self.assertRegex(text, r"(?i)never\s+claim.*uncommitted|cannot\s+be\s+cleanly\s+attributed")
        # A legacy run whose `scope` is null gets both git audits; a non-empty `commits` is audited in `worktree` scope too.
        self.assertIn(
            "**In `commits` scope, for a legacy run whose `scope` is `null`, and in any scope whenever `commits` is non-empty:**",
            text,
        )
        self.assertIn("**In `worktree` scope, for a legacy run whose `scope` is `null`, or whenever", text)
        self.assertRegex(text, r"(?is)`scope: null`.*plugin 0\.2\.0.*both this branch.*working-tree branch")
        self.assertRegex(text, r"(?is)`worktree` scope with a non-empty `commits`.*cannot attribute.*scope violation")
        self.assertIn("без `scope` — прогон старше этого поля", text)
        self.assertIn("description", text)
        self.assertIn("plan", text)
        self.assertRegex(text, r"(?i)/clear|compaction")
        self.assertRegex(text, r"(?i)never\s+edit")
        self.assertRegex(text, r"(?i)never.*(?:revert|commit|checkout|stash|reset)")
        # Fenced bash block hygiene + git -C + no direct herdr / --force invocations.
        blocks = self._bash_blocks(text)
        self.assertTrue(blocks)
        for block in blocks:
            self.assertNotIn("$(", block)
            self.assertNotIn("`", block)
            self.assertNotIn("$HR", block)
            self.assertNotIn('"<runner>"', block)
            self.assertNotIn("--force", block)
            self.assertNotRegex(block, r"(?m)^\s*herdr\b", "done skill must not invoke herdr directly")
            for line in block.splitlines():
                stripped = line.strip().removeprefix("<runner> exclusive -- ")
                if stripped.startswith("git "):
                    self.assertTrue(
                        stripped.startswith('git -C "<repo>" '),
                        f"git command must pass -C \"<repo>\": {stripped}",
                    )
            bare = re.sub(r"<[\w.]+>", "", block)
            self.assertNotRegex(bare, r"[<>]")

        # Open questions are raised one per message; the decisions are applied after one confirmation.
        report = self._section(text, "## 7. Deliver the critical audit in Russian")
        walk = self._section(text, "## 8. Walk through open questions one at a time")
        apply_ = self._section(text, "## 9. Sum up, confirm, apply")
        self.assertRegex(text, r"(?i)stays untouched until the user confirms the summary")

        self.assertIn("Вопросов: <N>", report)
        self.assertRegex(report, r"(?i)needs the user's decision")
        self.assertRegex(report, r"(?i)never list the questions")

        for copy in (
            "Вопрос <i>/<N>: <название> (замечание #<n>)", "О чём речь:", "Вариант A:", "Вариант B:",
            "Плюсы:", "Минусы:", "Рекомендую <X>, потому что", "Уже решено:",
            "Ответьте буквой, своим вариантом, «стоп» или «остальное по рекомендациям».",
            "«дальше сам»", "«решай сам»",
        ):
            self.assertIn(copy, walk)
        for rule in (
            r"never put more than one question in a message", r"end your turn", r"plain text",
            r"at least two", r"exactly one", r"same question",
            r"«да», «ок».*recommended variant", r"settles or changes a later question",
        ):
            self.assertRegex(walk, rf"(?i){rule}")

        for copy in (
            "Изменю:", "Оставляю как есть:", "Не решено:",
            'git -C "<repo>" rev-parse --abbrev-ref HEAD',
            'git -C "<repo>" -c core.quotePath=false status --short --untracked-files=normal',
            'git -C "<repo>" --literal-pathspecs commit -m "<message>" -- <paths>',
            "`branch`", "uncommitted_paths",
        ):
            self.assertIn(copy, apply_)
        for rule in (
            r"nothing to change", r"only a yes applies", r"ask again", r"not the whole commit",
            r"not always the current directory", r"run the project's checks",
            r"checks fail, do not commit", r"never push",
        ):
            self.assertRegex(apply_, rf"(?i){rule}")
        self.assertRegex(apply_, r"(?s)`commits`.*`null`.*«Внести эти правки и закоммитить\?»")
        self.assertRegex(apply_, r"(?s)`worktree`.*«Внести эти правки без коммита\?»")
        self.assertRegex(apply_, r"(?m)^\*\*Hard rule:\*\*.*before the user confirms the summary")

    def test_done_walkthrough_safety(self):
        text = self._read("done")
        report = self._section(text, "## 7. Deliver the critical audit in Russian")
        walk = self._section(text, "## 8. Walk through open questions one at a time")
        apply_ = self._section(text, "## 9. Sum up, confirm, apply")
        checks = {
            # A `worktree` run leaves every fix uncommitted, so that alone asks the user nothing.
            "uncommitted fixes are notes": (report, r"«применено, не закоммичено»"),
            "skipped fixes that ask nothing are still reported": (report, r"\*\*Пропущенные исправления:\*\*.*`skipped`"),
            "uncommitted fix is no question": (walk, r"«применено, не закоммичено» is not a question by itself"),
            "only variants step 9 can carry out": (walk, r"only variants step 9 can carry out"),
            "an own variant must be one step 9 can carry out": (walk, r"variant of the user's own that step 9 cannot carry out.*say so"),
            # Applying must neither commit before the checks nor throw away the user's work.
            "no mutating git until the yes": (
                text, r"until the user confirms the summary, never edit files and never run mutating git commands"
            ),
            "a detached HEAD is checked by ancestry": (apply_, r"`branch` is `HEAD`.*merge-base --is-ancestor <start_ref> HEAD"),
            "an untracked directory covers its files": (apply_, r"an entry ending in `/` covers every path under it"),
            "no destructive git while applying": (
                apply_, r"no `revert`, `checkout`, `restore`, `stash`, `reset`, `clean`, `switch` or `commit -a`"
            ),
            "the user's lines survive an edit": (apply_, r"keep their changes.*never delete, move, rename or rewrite the whole file"),
            "files are staged one by one": (apply_, r"never a directory or `\.`"),
            "a decision is committed whole or not at all": (apply_, r"committed whole or not at all"),
            "a shared file keeps the other decision out too": (
                apply_, r"shares a file with it.*repeat until nothing changes"
            ),
            "the summary marks what stays uncommitted": (apply_, r"«— останется незакоммиченным: <файл> с вашей работой»"),
            # Another review may be building on this machine.
            "checks take their turn in the build queue": (
                apply_, re.escape("<runner> exclusive -- sh -c 'cd \"<repo>\" && <command>'")
            ),
            "the commit takes its turn too": (
                apply_, re.escape('<runner> exclusive -- git -C "<repo>" --literal-pathspecs commit -m "<message>" -- <paths>')
            ),
            "paths are literal": (apply_, re.escape('git -C "<repo>" --literal-pathspecs add -- <paths>')),
            "the message cannot run a command": (apply_, r"escape every backtick.*in `<message>` with a backslash"),
            "a busy queue is retried, not bypassed": (apply_, r"exit code 75.*never in a shell loop"),
            "long checks get their own timeout": (apply_, r"--timeout <seconds>"),
            "a busy commit is retried": (apply_, r"exit code 75 on the commit.*run the same commit again later"),
            "a failed commit is not bypassed": (
                apply_, r"wrapper itself fails.*rejects the commit.*commit nothing: never bypass the wrapper or the hooks"
            ),
            "no hash without a commit": (apply_, r"or that nothing was committed and why"),
            "checks cover the whole tree": (apply_, r"checks ran on the whole working tree, uncommitted changes included"),
            # With nothing to commit, neither the question nor the report speaks of a commit.
            "nothing to commit asks without a commit": (
                apply_, re.escape("`worktree`, or every «Изменю:» line marked «останется незакоммиченным» → «Внести эти правки без коммита?»")
            ),
            "asked without a commit, nothing is committed": (apply_, r"you asked «без коммита»"),
            "the whole-tree note follows a commit": (apply_, r"when a commit was made and anything stayed uncommitted"),
            "checks run in the reviewed repo": (apply_, r"run the project's checks in `<repo>`"),
            "agy may write .git": (apply_, r"BypassSandbox"),
            "files left behind are named": (apply_, r"checks fail, do not commit.*name the files you changed"),
            "a refusal applies nothing": (apply_, r"«нет».*apply nothing"),
            "the confirmation is plain text": (apply_, r"plain text"),
            "stop phrases stay in the walkthrough": (walk, r"do not invoke `/herdr-review:auto-decide`"),
        }
        for name, (section, pattern) in checks.items():
            with self.subTest(name):
                self.assertRegex(section, rf"(?i){pattern}")

    def test_runner_discovery_preserves_symlink_resolution_and_sandbox_coverage(self):
        for skill in EXPECTED_SKILLS:
            text = self._read(skill)
            self.assertIn("realpath", text, f"{skill}: must preserve symlink resolution via realpath")
            self.assertRegex(text, r"(?i)symlink", f"{skill}: must cover symlinked skill directories")
            self.assertRegex(
                text,
                r"(?i)BypassSandbox: true.*(?:checking|resolving|realpath)|(?:checking|resolving|realpath).*BypassSandbox: true",
                f"{skill}: BypassSandbox must cover runner existence/resolution checks too",
            )

    def test_sandbox_guidance_and_bash_blocks_forbid_shell_wrappers(self):
        for skill in EXPECTED_SKILLS:
            text = self._read(skill)
            self.assertRegex(text, r"(?i)when\s+`?BypassSandbox`?\s+is\s+available|if\s+`?BypassSandbox`?\s+is\s+available")
            self.assertRegex(text, r"(?i)without\s+`?\$\(")
            self.assertRegex(text, r"(?i)without quotes|quotes around `<runner>`")
            self.assertNotIn('"<runner>"', text, f"{skill}: skill text must not quote <runner>")
            blocks = self._bash_blocks(text)
            self.assertTrue(blocks, f"{skill}: expected fenced bash blocks")
            for block in blocks:
                self.assertNotIn("$(", block, f"{skill}: bash block must not use command substitution")
                self.assertNotIn("`", block, f"{skill}: bash block must not use backticks")
                self.assertNotIn("$HR", block, f"{skill}: bash block must not use $HR")
                self.assertNotIn('"<runner>"', block, f"{skill}: bash block must not quote <runner>")
                bare = re.sub(r"<[\w.]+>", "", block)  # drop placeholders such as "<runner>" and "<run_dir>"
                self.assertNotRegex(bare, r"[<>]", f"{skill}: bash block must not use shell redirections")


class DocsAgyContractTest(unittest.TestCase):
    def test_readme_documents_agy_host_install_usage_and_cli_boundary(self):
        text = (PACKAGE_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("agy plugin install https://github.com/zinin/herdr-review", text)
        self.assertIn("Antigravity CLI", text)
        self.assertRegex(text, r"(?i)Antigravity App.*not|not.*Antigravity App")
        self.assertRegex(text, r"(?i)outside herdr")
        self.assertIn("~/.gemini/config/plugins/herdr-review", text)
        self.assertIn("~/.gemini/antigravity-cli/brain/", text)
        self.assertIn("/herdr-review:review", text)
        self.assertIn("/herdr-review:auto-decide", text)
        self.assertIn("agy is not signed in and shows its login screen", text)
        m = re.search(r"(?ms)^## Configure\n(.*?)(?=^## |\Z)", text)
        self.assertIsNotNone(m, "README must have a '## Configure' section")
        configure = m.group(1)
        self.assertIn("~/.gemini/config/plugins/herdr-review/", configure)

    def test_smoke_checklist_covers_agy_host_launch(self):
        text = (PACKAGE_ROOT / "tests" / "SMOKE.md").read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^16\.")
        self.assertIn("agy plugin install", text)
        self.assertIn("/herdr-review:review", text)
        self.assertIn("/herdr-review:auto-decide", text)

    def test_readme_and_smoke_cover_design_review_and_delegate(self):
        readme = (PACKAGE_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("/herdr-review:design-review", readme)
        self.assertIn("/herdr-review:delegate", readme)
        self.assertIn("--kind design-review", readme)
        self.assertIn("--kind delegate", readme)
        self.assertIn("skills/design-review", readme)
        self.assertIn("skills/delegate", readme)
        self.assertIn("--checkin", readme)
        self.assertIn("run reviews", readme)
        self.assertIn("run caller", readme)

        smoke = (PACKAGE_ROOT / "tests" / "SMOKE.md").read_text(encoding="utf-8")
        self.assertRegex(smoke, r"(?m)^17\.")
        self.assertRegex(smoke, r"(?m)^18\.")
        self.assertRegex(smoke, r"(?m)^19\.")
        self.assertIn("design-review", smoke)
        self.assertRegex(smoke, r"(?i)non-git|не git")
        self.assertRegex(smoke, r"(?i)codex.*onboarding|onboarding.*codex")
        self.assertIn("delegate", smoke)
        self.assertIn("subagent", smoke)
        self.assertIn("native", smoke)
        self.assertRegex(smoke, r"(?i)superpowers")
        self.assertRegex(smoke, r"(?i)preserved|stays open|остаётся открыт|не закрывается")

    def test_readme_and_smoke_cover_done_and_report(self):
        readme = (PACKAGE_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("five [Agent Skills]", readme)
        self.assertIn("/herdr-review:done", readme)
        self.assertIn("skills/done", readme)
        self.assertIn("~/.agents/skills/herdr-review-done", readme)
        self.assertIn("herdr-review report", readme)
        self.assertIn("--artifact", readme)
        self.assertIn("--review", readme)
        self.assertIn("decisions.md", readme)

        smoke = (PACKAGE_ROOT / "tests" / "SMOKE.md").read_text(encoding="utf-8")
        self.assertRegex(smoke, r"(?m)^20\.")
        m = re.search(r"(?ms)^20\.\s*(.*?)(?=^\d+\.|\Z)", smoke)
        self.assertIsNotNone(m, "SMOKE.md must have item 20.")
        item20 = m.group(1)
        self.assertIn("/herdr-review:done", item20)
        self.assertIn("herdr-review report", item20)
        self.assertIn("decisions.md", item20)
        self.assertRegex(item20, r"(?i)in-progress.*(?:refus|not close|leaves? tabs? open)")
        self.assertRegex(item20, r"(?i)aborted.*(?:refus|not close|leaves? tabs? open)")
        m = re.search(r"(?ms)^### `done` — .*?\n(.*?)(?=^### |\Z)", readme)
        self.assertIsNotNone(m, "README must have a '### `done`' section")
        self.assertIn("one at a time", m.group(1))
        self.assertIn("Read-only until you confirm", m.group(1))
        self.assertNotIn("Strictly read-only", m.group(1))
        self.assertIn("«да»", m.group(1))
        self.assertIn("checks pass", m.group(1))
        self.assertIn("uncommitted as a whole", m.group(1))
        self.assertIn("build queue", m.group(1))
        self.assertRegex(item20, r"(?i)one question per message")
        self.assertRegex(item20, r"(?i)until you confirm")


if __name__ == "__main__":
    unittest.main()
