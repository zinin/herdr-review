import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from herdr_review import PACKAGE_ROOT, __version__

AGY_SCHEMA = "https://antigravity.google/schemas/v1/plugin.json"
EXPECTED_SKILLS = ["auto-decide", "review"]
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
        self.assertFalse((PACKAGE_ROOT / "rules" / "AGENTS.md").exists())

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
            nm = re.search(r"^name:\s*(\S+)\s*$", fm, re.M)
            dm = re.search(r"^description:\s*(.+)$", fm, re.M)
            self.assertIsNotNone(nm)
            self.assertEqual(nm.group(1), skill)
            self.assertTrue(dm and dm.group(1).strip())
            self.assertLess(len(body.encode("utf-8")), AGY_SKILL_MAX_BYTES)


class AgyValidateTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("agy"), "agy binary not on PATH")
    def test_agy_plugin_validate_strict_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = stage_plugin_snapshot(Path(tmp)) if (PACKAGE_ROOT / ".git").exists() else PACKAGE_ROOT
            proc = subprocess.run(
                ["agy", "plugin", "validate", "--strict", "--json", str(snap)],
                capture_output=True, text=True, check=False,
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data.get("manifest"), ".antigravity-plugin/plugin.json")
        self.assertEqual(data.get("name"), "herdr-review")
        comp = data.get("components") or {}
        self.assertEqual(comp.get("skills"), 2)
        self.assertEqual(comp.get("hooks"), 0)
        bad = [f for f in data.get("findings") or [] if f.get("severity") in ("error", "warning")]
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
