"""What the change under review is: the branch's commits, or the whole working tree."""
from __future__ import annotations

from pathlib import Path

from . import PROMPTS_DIR, RUNNER_PATH
from .config import SCOPES
from .gitutil import NESTED_REPO, UntrackedFile, quote_path
from .render import dquote_escape, render_file, runner_cmd

# How many entries a reviewer prompt inlines before it points at the full list.
UNCOMMITTED_INLINE = 50
UNTRACKED_INLINE = 100


class ScopeError(Exception):
    """The requested scope holds nothing to review."""


def resolve_scope(requested: str, committed: bool, uncommitted: bool, base: str, merge_base: str) -> str:
    """`commits` or `worktree`. <committed>: the branch has committed changes against the merge-base;
    <uncommitted>: the working tree differs from HEAD."""
    if requested not in SCOPES:
        raise ScopeError(f"unknown scope '{requested}' (allowed: {', '.join(SCOPES)})")
    where = f"{base} ({merge_base[:12]})"
    if not committed and not uncommitted:
        raise ScopeError(f"nothing to review: the working tree equals {where}")
    if requested == "commits" and not committed:
        raise ScopeError(f"nothing committed on this branch since {where}; pass --scope worktree to review the uncommitted work")
    if requested == "auto":
        return "commits" if committed else "worktree"
    return requested


def uncommitted_counts(lines: list[str]) -> tuple[int, int]:
    """(changed tracked files, untracked entries) in `git status --short` lines."""
    untracked = sum(1 for line in lines if line.startswith("??"))
    return len(lines) - untracked, untracked


def human_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def uncommitted_block(lines: list[str], listing: Path) -> str:
    """The user's uncommitted files as the commits-scope reviewer prompt shows them."""
    if not lines:
        return "There are none: the working tree was clean when the review started."
    shown = lines[:UNCOMMITTED_INLINE]
    text = "```\n" + "\n".join(shown) + "\n```"
    if len(lines) > len(shown):
        text += f"\n\n…and {len(lines) - len(shown)} more: {listing} lists them all."
    return text


def untracked_line(f: UntrackedFile) -> str:
    """One untracked file as the reviewer reads it, in the prompt and in untracked.txt. A name that is not UTF-8
    or holds a control character is quoted as git quotes a path."""
    name = quote_path(f.path)
    # A nested repository is a directory: its size is no file size.
    line = f"- `{name}`" if f.skip == NESTED_REPO else f"- `{name}` ({human_size(f.size)})"
    if f.skip:
        line += f" — skip: {f.skip}"
    return line


def untracked_block(files: list[UntrackedFile], listing: Path) -> str:
    """The untracked files of the change as the worktree-scope reviewer prompt shows them."""
    if not files:
        return "There are none."
    lines = [untracked_line(f) for f in files[:UNTRACKED_INLINE]]
    if len(files) > UNTRACKED_INLINE:
        lines.append(f"- …and {len(files) - UNTRACKED_INLINE} more: `{listing}` lists them all with the same marks.")
    return "\n".join(lines)


def reviewer_steps(scope: str, merge_base: str, uncommitted: list[str], untracked: list[UntrackedFile], uncommitted_listing: Path, untracked_listing: Path) -> str:
    """Steps 1-2 of the reviewer prompt for <scope>."""
    if scope == "commits":
        return render_file(PROMPTS_DIR / "scope-commits.md", {
            "MERGE_BASE": merge_base, "UNCOMMITTED": uncommitted_block(uncommitted, uncommitted_listing),
        }).strip()
    return render_file(PROMPTS_DIR / "scope-worktree.md", {
        "MERGE_BASE": merge_base, "UNTRACKED": untracked_block(untracked, untracked_listing),
    }).strip()


def exclusive_rules(runner: Path | str) -> str:
    """The rules for heavy commands that the reviewer and the fixer prompts share: run them through <runner>'s
    `exclusive`, one at a time on this machine."""
    return render_file(PROMPTS_DIR / "exclusive.md", {"RUNNER": runner_cmd(runner)}).strip()


def orchestrator_fixer_dialog_rule(run_dir: Path | str, fixer_name: str) -> str:
    """Fixer-specific permission dialog bullet embedded into `supervision_rules()` for code review."""
    return (
        "       - the fixer: changing repository files is its job, and so is everything else its task file asks for → "
        f"confirm; deleting, moving or renaming a path from `{run_dir}/uncommitted.txt` → refuse. Committing follows "
        "the scope. In scope `commits` committing its fixes is its job too → confirm, but staging or committing a path "
        f"from `{run_dir}/uncommitted.txt` or from \"Files changed during the review\" in its task file (`git add "
        "<path>`, `git commit … -- <path>`) → refuse. In scope `worktree` it commits nothing: any `git add` or `git "
        "commit` → refuse with the dialog's own \"no\" option, then "
        f"`herdr agent prompt {fixer_name} \"Stage nothing and commit nothing: nothing is committed in this scope, "
        "as your task file says.\"`;"
    )


def supervision_rules(runner: Path | str, run_dir: Path | str, checkin_sec: int, *, fixer_rule: str = "") -> str:
    """Shared Phase 1/Phase 2 reviewer-supervision rules rendered into both `orchestrator.md` and `design-caller.md`."""
    fixer_block = ""
    if fixer_rule.strip():
        text = fixer_rule.strip("\n")
        if text.lstrip().startswith("- "):
            fixer_block = "\n" + (text if text.startswith("       - ") else f"       {text.lstrip()}")
        else:
            fixer_block = f"\n       - {text.lstrip()}"
    cmd = runner_cmd(runner)
    return render_file(PROMPTS_DIR / "supervise-reviewers.md", {
        "RUNNER": cmd,
        "RUNNER_DQUOTED": dquote_escape(cmd),
        "RUN_DIR": str(run_dir),
        "CHECKIN_SEC": str(checkin_sec),
        "FIXER_DIALOG_RULE": fixer_block,
    }).strip()


def design_workspace_rules(is_git: bool, workdir: Path | str, scratch_dir: Path | str) -> str:
    """Read-only workspace hard rules for `design-reviewer.md`, adapting to git vs non-git workspaces."""
    if is_git:
        return (
            f"- `{workdir}` is a git repository. Do NOT modify, move, or delete any file in the working tree, "
            "tracked or untracked, and do NOT create files in it. Reading files (committed or uncommitted), "
            "`git diff`, `git log`, `git status`, and running the project's own tests — through the wrapper "
            "that Heavy Commands below describes — are fine as long as they write only into gitignored paths. "
            "Do NOT run `git add`, `git commit`, `git stash`, `git checkout`, `git reset`, or anything else "
            "that changes the tree or the index.\n"
            f"- If you need a writable copy of the repository, copy it with `git clone \"{workdir}\" "
            f"\"{scratch_dir}/repo\"`. Never use `git worktree add`: it registers the copy in the repository "
            "and can create a branch there. Never run git in a copy made with `cp` or `rsync`: in a linked "
            "worktree `.git` is a file that points back at the repository, so such a copy shares its HEAD, "
            "index and branches."
        )
    return (
        f"- `{workdir}` is a plain directory (not a git repository). Do NOT modify, move, or delete any "
        "file in it, and do NOT create files in it. Reading files and running read-only inspections or "
        "the project's own tests — through the wrapper that Heavy Commands below describes — are fine as "
        f"long as they leave `{workdir}` untouched.\n"
        f"- If you need a writable copy for experiments, copy only what you need into `{scratch_dir}`."
    )


def kind_rules(kind: str, role: str, runner: Path | str) -> str:
    """What an agent of <kind> reads in its prompt beyond the rules every agent reads: for agy, its sandbox, its
    background tasks and CLAUDE.md; for codex in the `delegate` role, sandbox escalation for runner socket calls.
    <role> is "reviewer", "fixer", "orchestrator", or "delegate"; only the fixer and delegate are told to run
    `git add` and `git commit` outside the sandbox, which a reviewer never runs. "" for other kinds; otherwise the
    block after a blank line, so a template ends a paragraph with it."""
    cmd = runner_cmd(runner)
    if role == "delegate":
        if kind == "agy":
            return "\n\n" + render_file(PROMPTS_DIR / "agy-delegate.md", {"RUNNER": cmd}).strip()
        if kind == "codex":
            return "\n\n" + render_file(PROMPTS_DIR / "codex-delegate.md", {"RUNNER": cmd}).strip()
        return ""
    if kind != "agy":
        return ""
    if role == "orchestrator":
        return "\n\n" + render_file(PROMPTS_DIR / "agy-orchestrator.md", {"RUNNER": cmd}).strip()
    git = ", `git add`, `git commit`" if role == "fixer" else ""
    return "\n\n" + render_file(PROMPTS_DIR / "agy.md", {"RUNNER": cmd, "GIT_COMMANDS": git}).strip()


def fixer_skeleton(kind: str, scope: str, run_dir: Path | str, runner: Path | str = RUNNER_PATH, agent_kind: str = "") -> str:
    """The fixer's task skeleton, `auto` or `decision`, with the commit rules of <scope> and the heavy-command
    rules of <runner>; the commit, whose hooks may build or test, goes through <runner>'s build queue too. In scope
    `worktree` the change is uncommitted work and the fixer commits nothing: the rule reaches it in the skeleton
    itself, not through the orchestrator's memory. A fixer of <agent_kind> agy reads its rules there too."""
    values = {"RUN_DIR": str(run_dir)}
    rules = f"fixer-commit-{kind}.md" if scope == "commits" else "fixer-commit-none.md"
    return render_file(PROMPTS_DIR / f"fixer-{kind}.md", {
        **values, "COMMIT_RULES": render_file(PROMPTS_DIR / rules, {**values, "RUNNER": runner_cmd(runner)}).strip(),
        "EXCLUSIVE_RULES": exclusive_rules(runner),
        "KIND_RULES": kind_rules(agent_kind, "fixer", runner),
    })


def orchestrator_scope(scope: str, merge_base: str) -> str:
    """The scope line of the orchestrator's run facts."""
    if scope == "commits":
        return f"commits — the change is `git diff {merge_base} HEAD`; everything uncommitted is the user's own work and outside the change"
    return f"worktree — the change is `git diff {merge_base}`, committed and uncommitted, plus the untracked files the reviewers were given"
