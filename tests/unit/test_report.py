import copy
import errno
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from herdr_review import PROMPTS_DIR
from herdr_review.pool import RunnerError
from herdr_review.report import (
    MAX_ARTIFACT_BYTES,
    TRUNCATION_MARKER,
    _DECISIONS_LOG_MARKER,
    _activity_sort_key,
    _decode_bounded,
    _list_regular_files,
    _open_safe_dir,
    _read_run_file,
    build_report_index,
    candidate_summary,
    format_ambiguous_error,
    format_artifact_text,
    format_default_text,
    format_reviews_text,
    read_artifact,
    read_reviews,
    select_any_candidate,
)
from herdr_review.status import RunStatus


def _make_status(run_dir: Path, **fields) -> RunStatus:
    defaults = {
        "run_id": "hrtest",
        "repo": "/tmp/repo",
        "branch": "feat/demo",
        "base": "main",
        "merge_base": "aaaa1111",
        "autodecide": False,
        "layout": "tabs",
    }
    defaults.update(fields)
    st = RunStatus.create(run_dir, **defaults)
    return st


class ReportEngineTest(unittest.TestCase):
    def test_build_report_index_metadata_and_artifacts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / "20261207-120000-hrtest"
            run_dir.mkdir()
            (run_dir / "plan").mkdir()
            (run_dir / "reviews").mkdir()
            (run_dir / "agy").mkdir()
            (run_dir / "wrappers").mkdir()
            latest = root / "latest"
            latest.symlink_to(run_dir.name)

            st = _make_status(run_dir, commits=["1111aaa", "2222bbb"])
            st.set_phase("finished")
            st.add_agent(
                "hrtest-claude-opus",
                role="reviewer",
                profile="claude-opus",
                kind="claude",
                state="collected",
                result_ok=True,
            )
            st.add_agent(
                "hrtest-codex",
                role="reviewer",
                profile="codex",
                kind="codex",
                state="failed",
                result_ok=False,
            )
            st.add_agent(
                "hrtest-fixer",
                role="fixer",
                profile="claude-opus",
                kind="claude",
                state="idle",
                result_ok=False,
            )

            plan_copy = run_dir / "plan" / "spec.md"
            plan_text = "# Spec\nDo the thing.\n"
            plan_copy.write_text(plan_text, encoding="utf-8")

            report_text = "# Review Report\nAll done.\n"
            issues_text = "| # | Severity |\n|---|---|\n| 1 | Critical |\n"
            decisions_text = "## [Спорное 1/1] #1 Title\n### Итог\nOK\n"
            (run_dir / "report.md").write_text(report_text, encoding="utf-8")
            (run_dir / "issues.md").write_text(issues_text, encoding="utf-8")
            (run_dir / "decisions.md").write_text(decisions_text, encoding="utf-8")
            (run_dir / "orchestrator.md").write_text(
                "**Decision log (`/run/decisions.md`).** Always append to the end of `/run/decisions.md`.\n",
                encoding="utf-8",
            )
            # Internal files that must never be exposed
            (run_dir / "runner.log").write_text("SECRET_LOG_LINE\n", encoding="utf-8")
            (run_dir / "agy" / "state.json").write_text('{"secret": true}\n', encoding="utf-8")
            (run_dir / "wrappers" / "cmd").write_text("#!/bin/sh\n", encoding="utf-8")

            fix_reports = {
                "auto": "Auto fixes applied.\n",
                "10": "Fix 10 applied.\nLine 2.\n",
                "2": "Fix 2 applied.\n",
            }
            for fid, text in fix_reports.items():
                (run_dir / f"fix-{fid}-report.md").write_text(text, encoding="utf-8")

            fix_task_heads = {
                "auto": "## Fixes to apply\n- fix A\n- fix B",
                "10": "Issue: #10\nDecision: keep it simple",
                "2": "Issue: #2\nLocation: a.py:10",
            }
            boilerplate = "\n\n## Files changed during the review\nLong boilerplate " + ("x" * 500) + "\n"
            for fid, head in fix_task_heads.items():
                (run_dir / f"fix-{fid}.md").write_text(head + boilerplate, encoding="utf-8")

            rev_opus = "### Assessment\nLooks good.\n"
            rev_codex = "Partial output"
            rev_extra = "Extra reviewer notes.\n"
            (run_dir / "reviews" / "claude-opus.md").write_text(rev_opus, encoding="utf-8")
            (run_dir / "reviews" / "codex.md").write_text(rev_codex, encoding="utf-8")
            (run_dir / "reviews" / "extra.md").write_text(rev_extra, encoding="utf-8")

            run_json = {
                "run_kind": "review",
                "scope": "commits",
                "head": "deadbeef",
                "merge_base": "aaaa1111",
                "description": "implement report",
                "plan": f"{plan_copy} (a copy of /outside/spec.md)",
                "close_agents_on_finish": True,
                "herdr_socket_path": "/tmp/herdr.sock",
                "herdr_session": "sess-secret",
                "uncommitted": [
                    " M a.txt",
                    '?? "my notes/"',
                    'R  "old name.txt" -> "new name.txt"',
                    " M a.txt",
                ],
                "reviewers": [
                    {
                        "name": "hrtest-claude-opus",
                        "profile": "claude-opus",
                        "kind": "claude",
                        "args": ["--model", "opus"],
                        "env_keys": ["ANTHROPIC_API_KEY"],
                    },
                    {
                        "name": "hrtest-codex",
                        "profile": "codex",
                        "kind": "codex",
                        "args": ["--full-auto"],
                        "env_keys": ["OPENAI_API_KEY"],
                    },
                ],
            }

            status_before = copy.deepcopy(st.data)
            log_before = (run_dir / "runner.log").read_text(encoding="utf-8")
            status_file_before = (run_dir / "status.json").read_text(encoding="utf-8")

            # Pass via `latest` symlink to verify resolved run_dir
            idx = build_report_index(latest, st, run_json)

            self.assertEqual(idx["run_dir"], str(run_dir.resolve()))
            self.assertEqual(idx["run_kind"], "review")
            self.assertIs(idx["decisions_expected"], True)
            self.assertEqual(idx["scope"], "commits")
            self.assertEqual(idx["head"], "deadbeef")
            self.assertEqual(idx["merge_base"], "aaaa1111")
            self.assertEqual(idx["description"], "implement report")
            self.assertEqual(idx["plan"], run_json["plan"])
            self.assertIs(idx["close_agents_on_finish"], True)
            self.assertEqual(
                idx["uncommitted_paths"],
                ["a.txt", "my notes/", "old name.txt", "new name.txt"],
            )

            for secret_key in ("herdr_socket_path", "herdr_session", "reviewers", "args", "env_keys"):
                self.assertNotIn(secret_key, idx)
            serialized = json.dumps(idx)
            for secret_val in ("/tmp/herdr.sock", "sess-secret", "ANTHROPIC_API_KEY", "--full-auto", "SECRET_LOG_LINE"):
                self.assertNotIn(secret_val, serialized)

            # Caller's status.data and disk files must not be mutated
            self.assertEqual(st.data, status_before)
            self.assertNotIn("artifacts", st.data)
            self.assertEqual((run_dir / "runner.log").read_text(encoding="utf-8"), log_before)
            self.assertEqual((run_dir / "status.json").read_text(encoding="utf-8"), status_file_before)

            artifacts = idx["artifacts"]
            self.assertEqual(
                artifacts["report"],
                {"name": "report.md", "bytes": len(report_text.encode("utf-8")), "lines": 2},
            )
            self.assertEqual(
                artifacts["issues"],
                {"name": "issues.md", "bytes": len(issues_text.encode("utf-8")), "lines": 3},
            )
            self.assertEqual(
                artifacts["decisions"],
                {"name": "decisions.md", "bytes": len(decisions_text.encode("utf-8")), "lines": 3},
            )
            self.assertEqual(
                artifacts["plan"],
                {"name": "spec.md", "bytes": len(plan_text.encode("utf-8")), "lines": 2},
            )

            self.assertEqual([x["id"] for x in artifacts["fix_reports"]], ["auto", "2", "10"])
            self.assertEqual(
                artifacts["fix_reports"][0],
                {"id": "auto", "name": "fix-auto-report.md", "bytes": len(fix_reports["auto"].encode("utf-8")), "lines": 1},
            )
            self.assertEqual(
                artifacts["fix_reports"][2],
                {"id": "10", "name": "fix-10-report.md", "bytes": len(fix_reports["10"].encode("utf-8")), "lines": 2},
            )

            self.assertEqual([x["id"] for x in artifacts["fix_tasks"]], ["auto", "2", "10"])
            for entry in artifacts["fix_tasks"]:
                expected_head = fix_task_heads[entry["id"]]
                self.assertEqual(entry["name"], f"fix-{entry['id']}.md")
                self.assertEqual(entry["bytes"], len(expected_head.encode("utf-8")))
                self.assertEqual(entry["lines"], len(expected_head.splitlines()))

            self.assertEqual([r["profile"] for r in artifacts["reviews"]], ["claude-opus", "codex", "extra"])
            self.assertEqual(
                artifacts["reviews"][0],
                {
                    "profile": "claude-opus",
                    "name": "claude-opus.md",
                    "state": "collected",
                    "result_ok": True,
                    "collected": True,
                    "bytes": len(rev_opus.encode("utf-8")),
                    "lines": 2,
                },
            )
            self.assertEqual(
                artifacts["reviews"][1],
                {
                    "profile": "codex",
                    "name": "codex.md",
                    "state": "failed",
                    "result_ok": False,
                    "collected": False,
                    "bytes": len(rev_codex.encode("utf-8")),
                    "lines": 1,
                },
            )
            self.assertEqual(
                artifacts["reviews"][2],
                {
                    "profile": "extra",
                    "name": "extra.md",
                    "state": None,
                    "result_ok": False,
                    "collected": False,
                    "bytes": len(rev_extra.encode("utf-8")),
                    "lines": 1,
                },
            )

    def test_missing_run_json_and_non_staged_plan(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            st = _make_status(run_dir, merge_base=None)

            idx = build_report_index(run_dir, st, None)
            self.assertEqual(idx["run_kind"], "review")
            for key in ("scope", "head", "merge_base", "description", "plan", "uncommitted", "close_agents_on_finish"):
                self.assertIsNone(idx[key], key)
            self.assertEqual(idx["uncommitted_paths"], [])
            self.assertIs(idx["decisions_expected"], False)
            self.assertIsNone(idx["artifacts"]["plan"])
            self.assertIsNone(idx["artifacts"]["report"])
            self.assertEqual(idx["artifacts"]["fix_reports"], [])
            self.assertEqual(idx["artifacts"]["fix_tasks"], [])
            self.assertEqual(idx["artifacts"]["reviews"], [])

            # Free-text plan or in-repo path with no plan/ directory => artifacts["plan"] is None
            for plan_val in ("Build feature X with unit tests", "docs/plan.md", "(not provided)"):
                idx_plan = build_report_index(
                    run_dir,
                    st,
                    {"run_kind": "review", "plan": plan_val, "merge_base": "bbbb2222"},
                )
                self.assertIsNone(idx_plan["artifacts"]["plan"])
                self.assertEqual(idx_plan["merge_base"], "bbbb2222")

            # Invalid run_kind in run_json converts SessionError to RunnerError
            with self.assertRaises(RunnerError):
                build_report_index(run_dir, st, {"run_kind": "unknown-kind"})

            # Staged plan/ directory: prefers basename from run_json["plan"], else first sorted filename
            (run_dir / "plan").mkdir()
            (run_dir / "plan" / "a.md").write_text("Plan A\n", encoding="utf-8")
            (run_dir / "plan" / "spec.md").write_text("Plan Spec\n", encoding="utf-8")
            idx_pref = build_report_index(
                run_dir,
                st,
                {"run_kind": "review", "plan": f"{run_dir / 'plan' / 'spec.md'} (a copy of /outside/spec.md)"},
            )
            self.assertEqual(idx_pref["artifacts"]["plan"]["name"], "spec.md")
            idx_fallback = build_report_index(run_dir, st, None)
            self.assertEqual(idx_fallback["artifacts"]["plan"]["name"], "a.md")

    def test_decisions_expected_needs_the_decision_log_heading(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            st = _make_status(run_dir)
            legacy = "# Orchestrator\n- What was implemented: Phase 5 decisions.md persistence\n"
            (run_dir / "orchestrator.md").write_text(legacy, encoding="utf-8")
            self.assertIs(build_report_index(run_dir, st, None)["decisions_expected"], False)

            (run_dir / "orchestrator.md").write_text(
                legacy + "**Decision log (`/run/decisions.md`).** Always append to the end of `/run/decisions.md`.\n",
                encoding="utf-8",
            )
            self.assertIs(build_report_index(run_dir, st, None)["decisions_expected"], True)

    def test_orchestrator_prompt_keeps_the_decision_log_marker(self):
        template = (PROMPTS_DIR / "orchestrator.md").read_text(encoding="utf-8")
        self.assertIn(_DECISIONS_LOG_MARKER, template)

    def test_read_artifact_single_and_multi_selectors_and_errors(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            resolved_dir = str(run_dir.resolve())
            st = _make_status(run_dir)
            (run_dir / "plan").mkdir()
            (run_dir / "plan" / "plan.md").write_text("Step 1\n", encoding="utf-8")
            (run_dir / "report.md").write_text("Final report\n", encoding="utf-8")
            (run_dir / "issues.md").write_text("Issues table", encoding="utf-8")
            (run_dir / "decisions.md").write_text("Decision log\n", encoding="utf-8")
            (run_dir / "fix-auto-report.md").write_text("Auto done\n", encoding="utf-8")
            (run_dir / "fix-2-report.md").write_text("Fix 2 done", encoding="utf-8")
            (run_dir / "fix-10-report.md").write_text("Fix 10 done\n", encoding="utf-8")
            (run_dir / "fix-auto.md").write_text(
                "## Fixes to apply\n- a\n\n## Files changed during the review\nignored\n",
                encoding="utf-8",
            )
            (run_dir / "fix-2.md").write_text(
                "Issue: #2\nDecision: yes\n\n## Files changed during the review\nignored\n",
                encoding="utf-8",
            )

            run_json = {"run_kind": "review", "plan": f"{run_dir / 'plan' / 'plan.md'} (a copy of /tmp/p.md)"}

            for sel, expected_name, expected_content in (
                ("report", "report.md", "Final report\n"),
                ("issues", "issues.md", "Issues table"),
                ("decisions", "decisions.md", "Decision log\n"),
                ("plan", "plan.md", "Step 1\n"),
                ("fix-report:auto", "fix-auto-report.md", "Auto done\n"),
                ("fix-report:2", "fix-2-report.md", "Fix 2 done"),
                ("fix-task:2", "fix-2.md", "Issue: #2\nDecision: yes"),
            ):
                payload = read_artifact(run_dir, st, run_json, sel)
                self.assertEqual(
                    payload,
                    {
                        "run_dir": resolved_dir,
                        "artifact": sel,
                        "name": expected_name,
                        "content": expected_content,
                        "truncated": False,
                    },
                )
                rendered = format_artifact_text(payload)
                expected_rendered = expected_content if expected_content.endswith("\n") else expected_content + "\n"
                self.assertEqual(rendered, expected_rendered)

            multi_reports = read_artifact(run_dir, st, run_json, "fix-reports")
            self.assertEqual(
                multi_reports,
                {
                    "run_dir": resolved_dir,
                    "artifact": "fix-reports",
                    "items": [
                        {"id": "auto", "name": "fix-auto-report.md", "content": "Auto done\n", "truncated": False},
                        {"id": "2", "name": "fix-2-report.md", "content": "Fix 2 done", "truncated": False},
                        {"id": "10", "name": "fix-10-report.md", "content": "Fix 10 done\n", "truncated": False},
                    ],
                },
            )
            self.assertEqual(
                format_artifact_text(multi_reports),
                "--- fix-auto-report.md ---\nAuto done\n\n"
                "--- fix-2-report.md ---\nFix 2 done\n\n"
                "--- fix-10-report.md ---\nFix 10 done\n",
            )

            multi_tasks = read_artifact(run_dir, st, run_json, "fix-tasks")
            self.assertEqual(
                multi_tasks,
                {
                    "run_dir": resolved_dir,
                    "artifact": "fix-tasks",
                    "items": [
                        {"id": "auto", "name": "fix-auto.md", "content": "## Fixes to apply\n- a", "truncated": False},
                        {"id": "2", "name": "fix-2.md", "content": "Issue: #2\nDecision: yes", "truncated": False},
                    ],
                },
            )
            self.assertEqual(
                format_artifact_text(multi_tasks),
                "--- fix-auto.md ---\n## Fixes to apply\n- a\n\n"
                "--- fix-2.md ---\nIssue: #2\nDecision: yes\n",
            )

            # Error cases: missing, empty lists, unknown selector, path-traversal / invalid ids
            for bad in (
                "bogus",
                "fix-report:../status",
                "fix-task:bogus",
                "fix-report:99",
                "fix-task:99",
                "fix-report:",
                "fix-report:2\n",
                "fix-task:1/2",
            ):
                with self.assertRaises(RunnerError, msg=f"expected RunnerError for {bad!r}"):
                    read_artifact(run_dir, st, run_json, bad)

            with tempfile.TemporaryDirectory() as empty_td:
                empty_dir = Path(empty_td)
                empty_st = _make_status(empty_dir)
                for sel in ("report", "issues", "decisions", "plan", "fix-reports", "fix-tasks"):
                    with self.assertRaises(RunnerError, msg=f"expected RunnerError for missing {sel!r}"):
                        read_artifact(empty_dir, empty_st, None, sel)

    def test_fix_task_header_edge_cases(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            st = _make_status(run_dir)
            (run_dir / "fix-auto.md").write_bytes(
                b"## Fixes to apply\r\n- item 1\r\n\r\n## Files changed during the review  \r\nboilerplate\r\n"
            )
            no_heading_text = "Standalone fix instructions\nwith two lines\n"
            (run_dir / "fix-1.md").write_text(no_heading_text, encoding="utf-8")
            (run_dir / "fix-2.md").write_text("", encoding="utf-8")
            (run_dir / "fix-3.md").write_text("## Files changed during the review\nonly boilerplate\n", encoding="utf-8")

            idx = build_report_index(run_dir, st, None)
            tasks_idx = {entry["id"]: entry for entry in idx["artifacts"]["fix_tasks"]}
            self.assertEqual(list(tasks_idx), ["auto", "1", "2", "3"])

            auto_res = read_artifact(run_dir, st, None, "fix-task:auto")
            self.assertEqual(auto_res["content"], "## Fixes to apply\r\n- item 1")
            self.assertEqual(tasks_idx["auto"]["bytes"], len(auto_res["content"].encode("utf-8")))
            self.assertEqual(tasks_idx["auto"]["lines"], 2)

            one_res = read_artifact(run_dir, st, None, "fix-task:1")
            self.assertEqual(one_res["content"], no_heading_text)
            self.assertEqual(tasks_idx["1"]["bytes"], len(no_heading_text.encode("utf-8")))
            self.assertEqual(tasks_idx["1"]["lines"], 2)

            two_res = read_artifact(run_dir, st, None, "fix-task:2")
            self.assertEqual(two_res["content"], "")
            self.assertEqual(tasks_idx["2"]["bytes"], 0)
            self.assertEqual(tasks_idx["2"]["lines"], 0)

            three_res = read_artifact(run_dir, st, None, "fix-task:3")
            self.assertEqual(three_res["content"], "")
            self.assertEqual(tasks_idx["3"]["bytes"], 0)
            self.assertEqual(tasks_idx["3"]["lines"], 0)

    def test_read_reviews_selective_dedup_and_traversal_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            resolved_dir = str(run_dir.resolve())
            (run_dir / "reviews").mkdir()
            (run_dir / "reviews" / "claude-opus.md").write_text("Opus review\n", encoding="utf-8")
            (run_dir / "reviews" / "codex.md").write_text("Codex review", encoding="utf-8")
            st = _make_status(run_dir)
            st.add_agent(
                "hrtest-claude-opus",
                role="reviewer",
                profile="claude-opus",
                kind="claude",
                state="collected",
                result_ok=True,
            )
            st.add_agent(
                "hrtest-codex",
                role="reviewer",
                profile="codex",
                kind="codex",
                state="failed",
                result_ok=False,
            )
            run_json = {
                "run_kind": "review",
                "reviewers": [{"profile": "claude-opus"}, {"profile": "codex"}],
            }

            single = read_reviews(run_dir, st, run_json, ["codex"])
            self.assertEqual(
                single,
                {
                    "run_dir": resolved_dir,
                    "reviews": {
                        "codex": {
                            "path": str(run_dir.resolve() / "reviews" / "codex.md"),
                            "state": "failed",
                            "result_ok": False,
                            "collected": False,
                            "content": "Codex review",
                            "truncated": False,
                        }
                    },
                },
            )
            self.assertEqual(format_reviews_text(single), "Codex review\n")

            multi = read_reviews(run_dir, st, run_json, ["codex", "claude-opus", "codex"])
            self.assertEqual(list(multi["reviews"]), ["codex", "claude-opus"])
            self.assertTrue(multi["reviews"]["claude-opus"]["collected"])
            self.assertEqual(
                format_reviews_text(multi),
                "--- review: codex ---\nCodex review\n\n"
                "--- review: claude-opus ---\nOpus review\n",
            )

            with self.assertRaises(RunnerError) as ctx:
                read_reviews(run_dir, st, run_json, ["gemini"])
            msg = str(ctx.exception)
            self.assertIn("gemini", msg)
            self.assertIn("claude-opus", msg)
            self.assertIn("codex", msg)

            for bad_profile in ("../run", "a/b", "..", ".", "", "a\\b"):
                with self.assertRaises(RunnerError, msg=f"expected RunnerError for {bad_profile!r}"):
                    read_reviews(run_dir, st, run_json, [bad_profile])

            with self.assertRaises(RunnerError):
                read_reviews(run_dir, st, run_json, [])

            # Validate all profiles up front before touching disk (even when an earlier profile is missing or exists)
            for bad_batch in (["missing", "../evil"], ["codex", "../evil"]):
                with mock.patch("herdr_review.report._read_run_file", wraps=_read_run_file) as read_mock:
                    with self.assertRaises(RunnerError) as ctx:
                        read_reviews(run_dir, st, run_json, bad_batch)
                    self.assertIn("invalid reviewer profile name", str(ctx.exception))
                    read_mock.assert_not_called()

    def test_symlink_rejection_leaf_and_directories(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            outside_dir = base / "outside"
            outside_dir.mkdir()
            secret_file = outside_dir / "secret.txt"
            secret_file.write_text("TOP SECRET\n", encoding="utf-8")
            (outside_dir / "passwd.md").write_text("root:x:0:0\n", encoding="utf-8")
            (outside_dir / "ext-plan.md").write_text("External plan\n", encoding="utf-8")
            (outside_dir / "orch.md").write_text(
                "**Decision log (`/run/decisions.md`).** Always append to the end of `/run/decisions.md`.\n",
                encoding="utf-8",
            )

            # Case 1: symlinked leaf report.md, symlinked reviews/ dir, symlinked plan/ dir, FIFO issues.md, symlinked orchestrator.md
            run1 = base / "run1"
            run1.mkdir()
            st1 = _make_status(run1)
            (run1 / "report.md").symlink_to(secret_file)
            (run1 / "reviews").symlink_to(outside_dir)
            (run1 / "plan").symlink_to(outside_dir)
            (run1 / "orchestrator.md").symlink_to(outside_dir / "orch.md")
            os.mkfifo(run1 / "issues.md")

            idx1 = build_report_index(run1, st1, None)
            self.assertIsNone(idx1["artifacts"]["report"])
            self.assertIsNone(idx1["artifacts"]["issues"])
            self.assertIsNone(idx1["artifacts"]["plan"])
            self.assertEqual(idx1["artifacts"]["reviews"], [])
            self.assertIs(idx1["decisions_expected"], False)

            for sel in ("report", "issues", "plan"):
                with self.assertRaises(RunnerError):
                    read_artifact(run1, st1, None, sel)
            with self.assertRaises(RunnerError):
                read_reviews(run1, st1, None, ["passwd"])
            # format_default_text must fall back rather than leaking symlinked report.md
            fallback = format_default_text(run1, st1, None)
            self.assertNotIn("TOP SECRET", fallback)
            self.assertIn("report.md ещё не создан", fallback)

            # Case 2: real reviews/ dir containing symlinked evil.md, intra-dir symlink to runner.log,
            # plus subdirectory named issues.md
            run2 = base / "run2"
            run2.mkdir()
            st2 = _make_status(run2)
            (run2 / "reviews").mkdir()
            (run2 / "runner.log").write_text("INTERNAL LOG\n", encoding="utf-8")
            (run2 / "decisions.md").symlink_to(run2 / "runner.log")
            (run2 / "reviews" / "evil.md").symlink_to(secret_file)
            (run2 / "reviews" / "good.md").write_text("Good review\n", encoding="utf-8")
            (run2 / "issues.md").mkdir()

            idx2 = build_report_index(run2, st2, None)
            self.assertIsNone(idx2["artifacts"]["issues"])
            self.assertIsNone(idx2["artifacts"]["decisions"])
            self.assertEqual([r["profile"] for r in idx2["artifacts"]["reviews"]], ["good"])
            with self.assertRaises(RunnerError):
                read_artifact(run2, st2, None, "issues")
            with self.assertRaises(RunnerError):
                read_artifact(run2, st2, None, "decisions")
            with self.assertRaises(RunnerError):
                read_reviews(run2, st2, None, ["evil"])

            # Unexpected OSError (e.g. permission denied on regular file) raises RunnerError
            if os.geteuid() != 0:
                unreadable = run2 / "report.md"
                unreadable.write_text("hidden\n", encoding="utf-8")
                unreadable.chmod(0o000)
                try:
                    with self.assertRaises(RunnerError):
                        read_artifact(run2, st2, None, "report")
                finally:
                    unreadable.chmod(0o600)

            # ELOOP from os.open (on root, subdir, or leaf) returns None cleanly without leaking fds
            (run2 / "report.md").write_text("ok\n", encoding="utf-8")
            real_open = os.open

            def fake_open_eloop(path, flags, mode=0o777, *, dir_fd=None):
                if path in ("reviews", "report.md") and isinstance(dir_fd, int):
                    raise OSError(errno.ELOOP, "Too many levels of symbolic links")
                return real_open(path, flags, mode, dir_fd=dir_fd)

            with mock.patch("herdr_review.report.os.open", side_effect=fake_open_eloop):
                with _open_safe_dir(run2, "reviews") as dfd:
                    self.assertIsNone(dfd)
                self.assertIsNone(_read_run_file(run2, "report.md"))

    def test_truncation_at_max_artifact_bytes_preserves_utf8_boundary(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            (run_dir / "reviews").mkdir()
            st = _make_status(run_dir)
            # 1-byte 'a' + repeated 2-byte 'ж' so byte MAX_ARTIFACT_BYTES splits a 2-byte character
            big_text = "a" + ("ж" * (MAX_ARTIFACT_BYTES // 2 + 100))
            (run_dir / "report.md").write_text(big_text, encoding="utf-8")
            (run_dir / "fix-1-report.md").write_text(big_text, encoding="utf-8")
            (run_dir / "reviews" / "codex.md").write_text(big_text, encoding="utf-8")
            (run_dir / "reviews" / "opus.md").write_text("Short review\n", encoding="utf-8")

            art = read_artifact(run_dir, st, None, "report")
            self.assertIs(art["truncated"], True)
            self.assertNotIn("\ufffd", art["content"])
            self.assertLessEqual(len(art["content"].encode("utf-8")), MAX_ARTIFACT_BYTES)
            self.assertTrue(art["content"].startswith("aж"))

            default_text = format_default_text(run_dir, st, None)
            self.assertTrue(default_text.endswith(TRUNCATION_MARKER + "\n"))
            self.assertNotIn("\ufffd", default_text)

            single_art_text = format_artifact_text(art)
            self.assertTrue(single_art_text.endswith(TRUNCATION_MARKER + "\n"))

            multi_art = read_artifact(run_dir, st, None, "fix-reports")
            self.assertIs(multi_art["items"][0]["truncated"], True)
            self.assertNotIn("\ufffd", multi_art["items"][0]["content"])
            multi_art_text = format_artifact_text(multi_art)
            self.assertIn(TRUNCATION_MARKER, multi_art_text)

            rev = read_reviews(run_dir, st, None, ["codex"])
            self.assertIs(rev["reviews"]["codex"]["truncated"], True)
            self.assertNotIn("\ufffd", rev["reviews"]["codex"]["content"])
            self.assertTrue(format_reviews_text(rev).endswith(TRUNCATION_MARKER + "\n"))

            multi_rev = read_reviews(run_dir, st, None, ["codex", "opus"])
            multi_rev_text = format_reviews_text(multi_rev)
            self.assertIn("--- review: codex ---\n", multi_rev_text)
            self.assertIn(TRUNCATION_MARKER + "\n\n--- review: opus ---\nShort review\n", multi_rev_text)

            # Verify 3-byte (€) and 4-byte (😀) UTF-8 splits at every intermediate cut byte
            for ch in ("€", "😀"):
                raw = ("a" + ch * 3).encode("utf-8")
                char_len = len(ch.encode("utf-8"))
                for cut in range(1, char_len):
                    text, trunc = _decode_bounded(raw, limit=1 + cut)
                    self.assertIs(trunc, True)
                    self.assertEqual(text, "a")
                    self.assertNotIn("\ufffd", text)
                text_full, trunc_full = _decode_bounded(raw, limit=1 + char_len)
                self.assertIs(trunc_full, True)
                self.assertEqual(text_full, "a" + ch)
                self.assertNotIn("\ufffd", text_full)

    def test_format_default_text_present_empty_and_aborted_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            resolved_dir = str(run_dir.resolve())
            st = _make_status(run_dir)
            st.set_phase("reviewing")

            # Missing report.md
            missing = format_default_text(run_dir, st, None)
            self.assertEqual(
                missing,
                f"run hrtest  phase: reviewing — report.md ещё не создан\ndir: {resolved_dir}\n",
            )

            # Whitespace-only report.md
            (run_dir / "report.md").write_text("   \n\t\n", encoding="utf-8")
            blank = format_default_text(run_dir, st, None)
            self.assertEqual(
                blank,
                f"run hrtest  phase: reviewing — report.md ещё не создан\ndir: {resolved_dir}\n",
            )

            # Aborted with abort_reason
            st.set("abort_reason", "orchestrator failed to start")
            st.set_phase("aborted")
            aborted = format_default_text(run_dir, st, None)
            self.assertEqual(
                aborted,
                f"run hrtest  phase: aborted — report.md ещё не создан\n"
                f"dir: {resolved_dir}\n"
                f"abort_reason: orchestrator failed to start\n",
            )

            # Non-empty report.md (without trailing newline -> gets trailing newline)
            (run_dir / "report.md").write_text("# Done\nAll clean", encoding="utf-8")
            present = format_default_text(run_dir, st, None)
            self.assertEqual(present, "# Done\nAll clean\n")

            # Non-empty report.md (already with trailing newline -> verbatim)
            (run_dir / "report.md").write_text("# Done\nAll clean\n", encoding="utf-8")
            present2 = format_default_text(run_dir, st, None)
            self.assertEqual(present2, "# Done\nAll clean\n")

    def test_build_report_index_strips_codex_pane_baseline(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            st = _make_status(run_dir)
            st.set_phase("finished")
            large_baseline = "\n".join(f"pane baseline row {i}" for i in range(10_000))
            st.add_agent(
                "hrtest-codex",
                role="reviewer",
                profile="codex",
                kind="codex",
                state="collected",
                result_ok=True,
                last_screen="Codex final screen\n",
                codex_launch_generation=2,
                codex_pane_baseline=large_baseline,
                codex_pane_baseline_generation=2,
            )
            st.add_agent(
                "hrtest-claude-opus",
                role="reviewer",
                profile="claude-opus",
                kind="claude",
                state="collected",
                result_ok=True,
                last_screen="Claude final screen\n",
            )
            status_before = copy.deepcopy(st.data)

            idx = build_report_index(run_dir, st, None)

            codex_agent = idx["agents"]["hrtest-codex"]
            self.assertNotIn("codex_pane_baseline", codex_agent)
            self.assertNotIn("codex_pane_baseline_generation", codex_agent)
            self.assertEqual(codex_agent["last_screen"], "Codex final screen\n")
            self.assertEqual(codex_agent["codex_launch_generation"], 2)
            self.assertEqual(idx["agents"]["hrtest-claude-opus"]["last_screen"], "Claude final screen\n")
            self.assertNotIn("pane baseline row", json.dumps(idx))

            # status.data must remain unmutated
            self.assertEqual(st.data, status_before)
            self.assertEqual(st.data["agents"]["hrtest-codex"]["codex_pane_baseline"], large_baseline)
            self.assertEqual(st.data["agents"]["hrtest-codex"]["codex_pane_baseline_generation"], 2)

    def test_dir_fd_traversal_prevents_intermediate_symlink_toctou_and_leaks(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            run_dir = base / "run"
            (run_dir / "a" / "b").mkdir(parents=True)
            (run_dir / "a" / "b" / "target.md").write_text("SAFE INSIDE\n", encoding="utf-8")
            (run_dir / "a" / "b" / "other.md").write_text("OTHER\n", encoding="utf-8")
            outside = base / "outside"
            (outside / "b").mkdir(parents=True)
            (outside / "b" / "target.md").write_text("OUTSIDE SECRET\n", encoding="utf-8")

            fds_before = set(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None

            # Verify step-by-step dir_fd openat traversal and scandir(fd)
            open_calls: list[tuple[object, int, object]] = []
            scandir_args: list[object] = []
            real_open = os.open
            real_scandir = os.scandir

            def spy_open(path, flags, mode=0o777, *, dir_fd=None):
                open_calls.append((path, flags, dir_fd))
                return real_open(path, flags, mode, dir_fd=dir_fd)

            def spy_scandir(path="."):
                scandir_args.append(path)
                return real_scandir(path)

            with mock.patch("herdr_review.report.os.open", side_effect=spy_open), mock.patch(
                "herdr_review.report.os.scandir", side_effect=spy_scandir
            ):
                self.assertEqual(_read_run_file(run_dir, "a", "b", "target.md"), ("SAFE INSIDE\n", False))
                self.assertEqual(_list_regular_files(run_dir, "a", "b"), ["other.md", "target.md"])

            dir_fd_steps = [(p, fl, dfd) for p, fl, dfd in open_calls if isinstance(dfd, int)]
            step_paths = [p for p, _, _ in dir_fd_steps]
            self.assertIn("a", step_paths)
            self.assertIn("b", step_paths)
            self.assertIn("target.md", step_paths)
            for p, fl, _ in dir_fd_steps:
                self.assertTrue(fl & os.O_NOFOLLOW, f"expected O_NOFOLLOW for {p!r}")
                if p in ("a", "b"):
                    self.assertTrue(fl & os.O_DIRECTORY, f"expected O_DIRECTORY for subdir {p!r}")
            self.assertTrue(scandir_args and all(isinstance(arg, int) for arg in scandir_args))

            # Real TOCTOU simulation: swap `a` to symlink -> `outside` immediately after opening `a`
            swapped = False

            def swap_after_a(path, flags, mode=0o777, *, dir_fd=None):
                nonlocal swapped
                fd = real_open(path, flags, mode, dir_fd=dir_fd)
                if not swapped and path == "a" and isinstance(dir_fd, int):
                    swapped = True
                    (run_dir / "a").rename(run_dir / "a_moved")
                    (run_dir / "a").symlink_to(outside)
                return fd

            with mock.patch("herdr_review.report.os.open", side_effect=swap_after_a):
                res = _read_run_file(run_dir, "a", "b", "target.md")
            self.assertTrue(swapped)
            self.assertEqual(res, ("SAFE INSIDE\n", False))
            # Now that `a` is a symlink before traversal starts, both read and list reject it
            self.assertIsNone(_read_run_file(run_dir, "a", "b", "target.md"))
            self.assertEqual(_list_regular_files(run_dir, "a", "b"), [])

            # Real on-disk symlink loops return None / [] cleanly
            (run_dir / "loop_dir").symlink_to(run_dir / "loop_dir")
            (run_dir / "loop_file.md").symlink_to(run_dir / "loop_file.md")
            self.assertEqual(_list_regular_files(run_dir, "loop_dir"), [])
            self.assertIsNone(_read_run_file(run_dir, "loop_dir", "x.md"))
            self.assertIsNone(_read_run_file(run_dir, "loop_file.md"))

            # Simulated ELOOP from os.open on subdir (macOS behavior) and leaf closes fds cleanly
            (run_dir / "real_sub").mkdir()
            (run_dir / "real_sub" / "ok.md").write_text("ok\n", encoding="utf-8")

            def eloop_on_target(target_name: str):
                def _fake_open(path, flags, mode=0o777, *, dir_fd=None):
                    if path == target_name and isinstance(dir_fd, int):
                        raise OSError(errno.ELOOP, "Too many levels of symbolic links")
                    return real_open(path, flags, mode, dir_fd=dir_fd)
                return _fake_open

            with mock.patch("herdr_review.report.os.open", side_effect=eloop_on_target("real_sub")):
                self.assertIsNone(_read_run_file(run_dir, "real_sub", "ok.md"))
                self.assertEqual(_list_regular_files(run_dir, "real_sub"), [])
            with mock.patch("herdr_review.report.os.open", side_effect=eloop_on_target("ok.md")):
                self.assertIsNone(_read_run_file(run_dir, "real_sub", "ok.md"))

            # Unreadable subdir raises RunnerError without leaking parent dir_fd
            if os.geteuid() != 0:
                locked = run_dir / "locked_sub"
                locked.mkdir()
                locked.chmod(0o000)
                try:
                    with self.assertRaises(RunnerError):
                        _list_regular_files(run_dir, "locked_sub")
                    with self.assertRaises(RunnerError):
                        _read_run_file(run_dir, "locked_sub", "file.md")
                finally:
                    locked.chmod(0o700)

            if fds_before is not None:
                fds_after = set(os.listdir("/proc/self/fd"))
                self.assertEqual(fds_after, fds_before, f"leaked file descriptors: {fds_after - fds_before}")

    def test_malformed_agents_in_status_json_fall_back_to_reviewer_defaults(self):
        for agents in (None, [], {"x": None}):
            with self.subTest(agents=agents), tempfile.TemporaryDirectory() as td:
                run_dir = Path(td)
                resolved = run_dir.resolve()
                (run_dir / "reviews").mkdir()
                (run_dir / "reviews" / "codex.md").write_text("Codex review\n", encoding="utf-8")
                (run_dir / "status.json").write_text(
                    json.dumps({"run_id": "hrtest", "phase": "finished", "agents": agents}), encoding="utf-8"
                )
                st = RunStatus.load(run_dir)

                idx = build_report_index(run_dir, st, None)
                self.assertEqual(
                    idx["artifacts"]["reviews"],
                    [
                        {
                            "profile": "codex",
                            "name": "codex.md",
                            "state": None,
                            "result_ok": False,
                            "collected": False,
                            "bytes": 13,
                            "lines": 1,
                        }
                    ],
                )

                self.assertEqual(
                    read_reviews(run_dir, st, None, ["codex"]),
                    {
                        "run_dir": str(resolved),
                        "reviews": {
                            "codex": {
                                "path": str(resolved / "reviews" / "codex.md"),
                                "state": None,
                                "result_ok": False,
                                "collected": False,
                                "content": "Codex review\n",
                                "truncated": False,
                            }
                        },
                    },
                )

    @unittest.skipUnless(hasattr(socket, "AF_UNIX"), "needs Unix domain sockets")
    def test_unix_socket_at_artifact_path_is_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            st = _make_status(run_dir)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.bind(str(run_dir / "issues.md"))
                idx = build_report_index(run_dir, st, None)
            finally:
                sock.close()
            self.assertIsNone(idx["artifacts"]["issues"])

    def test_fix_ids_with_non_ascii_digits_are_invalid(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            st = _make_status(run_dir)
            for selector, kind in (("fix-report:١٢", "fix-report"), ("fix-task:١٢", "fix-task")):
                with self.assertRaises(RunnerError, msg=selector) as ctx:
                    read_artifact(run_dir, st, None, selector)
                self.assertIn(f"invalid {kind} selector", str(ctx.exception))
                self.assertNotIn("not found", str(ctx.exception))

            # Files named with such ids never enter the index either
            (run_dir / "fix-١٢-report.md").write_text("Fix report\n", encoding="utf-8")
            (run_dir / "fix-١٢.md").write_text("Fix task\n", encoding="utf-8")
            idx = build_report_index(run_dir, st, None)
            self.assertEqual(idx["artifacts"]["fix_reports"], [])
            self.assertEqual(idx["artifacts"]["fix_tasks"], [])

    def test_oversized_fix_task_is_truncated_only_without_heading_before_cutoff(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            st = _make_status(run_dir)
            head = "## Fixes to apply\n- fix A"
            (run_dir / "fix-1.md").write_text(
                head + "\n\n## Files changed during the review\n" + "x" * (MAX_ARTIFACT_BYTES + 100),
                encoding="utf-8",
            )
            (run_dir / "fix-2.md").write_text("y" * (MAX_ARTIFACT_BYTES + 100), encoding="utf-8")

            with_heading = read_artifact(run_dir, st, None, "fix-task:1")
            self.assertIs(with_heading["truncated"], False)
            self.assertEqual(with_heading["content"], head)

            without_heading = read_artifact(run_dir, st, None, "fix-task:2")
            self.assertIs(without_heading["truncated"], True)
            self.assertEqual(without_heading["content"], "y" * MAX_ARTIFACT_BYTES)

    def test_delegate_report_index_exposes_metadata_sanitized_docs_and_staged_artifacts(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            resolved_dir = str(run_dir.resolve())
            (run_dir / "docs").mkdir()

            report_text = "# Отчёт\nВыполнено всё.\n"
            handoff_text = "# Delegated Plan Execution\nRun dl01\n"
            plan_text = "# Plan\nTask 1\n"
            design_text = "# Design\nDetails\n"
            context_text = "# Context\nSession notes\n"
            instructions_text = "Keep changes minimal.\n"

            (run_dir / "report.md").write_text(report_text, encoding="utf-8")
            (run_dir / "handoff.md").write_text(handoff_text, encoding="utf-8")
            (run_dir / "docs" / "plan.md").write_text(plan_text, encoding="utf-8")
            (run_dir / "docs" / "design.md").write_text(design_text, encoding="utf-8")
            (run_dir / "docs" / "context.md").write_text(context_text, encoding="utf-8")
            (run_dir / "docs" / "instructions.md").write_text(instructions_text, encoding="utf-8")

            st = RunStatus.create(
                run_dir,
                run_id="dl01",
                run_kind="delegate",
                tab_title="  tab-names  ",
                is_git=True,
                repo="/tmp/repo",
                branch="feat/tab-names",
                mode="subagent",
                skill="superpowers:subagent-driven-development",
                layout="tabs",
            )
            st.set_phase("finished")
            st.add_agent(
                "dl01-codex",
                role="delegate",
                profile="codex",
                kind="codex",
                state="done",
                tab="w1:t2",
                pane="w1:p2",
                tab_label="dl: tab-names",
            )

            staged_plan = str(run_dir / "docs" / "plan.md")
            staged_design = str(run_dir / "docs" / "design.md")
            staged_context = str(run_dir / "docs" / "context.md")
            staged_instructions = str(run_dir / "docs" / "instructions.md")
            run_json = {
                "run_kind": "delegate",
                "run_id": "dl01",
                "is_git": True,
                "tab_title": "  tab-names  ",
                "mode": "subagent",
                "skill": "superpowers:subagent-driven-development",
                "head": "deadbeef",
                "uncommitted": [" M local.txt", "?? scratch.txt"],
                "herdr_session": "sess-secret",
                "herdr_socket_path": "/tmp/herdr.sock",
                "worker": {
                    "name": "dl01-codex",
                    "profile": "codex",
                    "kind": "codex",
                    "args": ["--full-auto"],
                    "env_keys": ["OPENAI_API_KEY"],
                },
                "docs": {
                    "plan": {
                        "original": "/ext/plan.md",
                        "canonical": "/ext/plan.md",
                        "staged": staged_plan,
                        "path": staged_plan,
                        "env": {"SECRET_KEY": "secret-val"},
                        "args": ["--secret-arg"],
                    },
                    "design": {
                        "original": "/repo/docs/design.md",
                        "staged": None,
                        "path": "/repo/docs/design.md",
                    },
                    "draft": {
                        "original": "/ext/draft.md",
                        "staged": str(run_dir / "docs" / "draft.md"),
                        "path": str(run_dir / "docs" / "draft.md"),
                    },
                    "context": {
                        "original": "/ext/context.md",
                        "staged": staged_context,
                        "path": staged_context,
                    },
                    "instructions": {
                        "original": None,
                        "staged": staged_instructions,
                        "path": staged_instructions,
                    },
                    "notes": {
                        "original": "/ext/notes.md",
                        "staged": "/run/docs/notes.md",
                        "path": "/run/docs/notes.md",
                    },
                    "unknown_role": {
                        "original": "/ext/evil.md",
                        "staged": True,
                        "path": "/ext/evil.md",
                    },
                },
            }

            idx = build_report_index(run_dir, st, run_json)
            self.assertEqual(idx["run_kind"], "delegate")
            self.assertEqual(idx["tab_title"], "tab-names")
            self.assertEqual(idx["mode"], "subagent")
            self.assertEqual(idx["skill"], "superpowers:subagent-driven-development")
            self.assertEqual(idx["uncommitted"], [" M local.txt", "?? scratch.txt"])
            self.assertEqual(idx["uncommitted_paths"], ["local.txt", "scratch.txt"])
            self.assertIs(idx["caller_is_run_tab"], False)
            self.assertEqual(
                idx["docs"],
                {
                    "plan": {"original": "/ext/plan.md", "canonical": "/ext/plan.md", "staged": True},
                    "design": {"original": "/repo/docs/design.md", "canonical": None, "staged": False},
                    "draft": {"original": "/ext/draft.md", "canonical": None, "staged": True},
                    "context": {"original": "/ext/context.md", "canonical": None, "staged": True},
                    "instructions": {"original": None, "canonical": None, "staged": True},
                },
            )
            # No raw run.json internals or staged paths leaked
            serialized = json.dumps(idx)
            for forbidden in (
                "sess-secret",
                "/tmp/herdr.sock",
                "--full-auto",
                "OPENAI_API_KEY",
                "SECRET_KEY",
                "secret-val",
                "--secret-arg",
                staged_plan,
                staged_design,
                staged_context,
                staged_instructions,
                "unknown_role",
                "/ext/notes.md",
            ):
                self.assertNotIn(forbidden, serialized)
            for entry in idx["docs"].values():
                self.assertEqual(set(entry), {"original", "canonical", "staged"})

            artifacts = idx["artifacts"]
            for key, filename, text in (
                ("report", "report.md", report_text),
                ("handoff", "handoff.md", handoff_text),
                ("plan", "plan.md", plan_text),
                ("design", "design.md", design_text),
                ("context", "context.md", context_text),
                ("instructions", "instructions.md", instructions_text),
            ):
                self.assertEqual(
                    artifacts[key],
                    {"name": filename, "bytes": len(text.encode("utf-8")), "lines": len(text.splitlines())},
                    key,
                )
                payload = read_artifact(run_dir, st, run_json, key)
                self.assertEqual(
                    payload,
                    {
                        "run_dir": resolved_dir,
                        "artifact": key,
                        "name": filename,
                        "content": text,
                        "truncated": False,
                    },
                )
                self.assertEqual(format_artifact_text(payload), text)

            # Whitespace-only tab_title normalizes to None
            st_ws = RunStatus.create(run_dir, run_id="dl01", run_kind="delegate", tab_title="   \t  ", layout="tabs")
            idx_ws = build_report_index(run_dir, st_ws, {**run_json, "tab_title": "   "})
            self.assertIsNone(idx_ws["tab_title"])

            # Unknown selector error lists the new selectors
            with self.assertRaises(RunnerError) as ctx:
                read_artifact(run_dir, st, run_json, "bogus")
            for sel in ("handoff", "design", "context", "instructions"):
                self.assertIn(sel, str(ctx.exception))

            # plan/ still takes precedence over docs/plan.* when both exist
            (run_dir / "plan").mkdir()
            (run_dir / "plan" / "spec.md").write_text("Review plan\n", encoding="utf-8")
            idx_both = build_report_index(run_dir, st, run_json)
            self.assertEqual(idx_both["artifacts"]["plan"]["name"], "spec.md")
            self.assertEqual(read_artifact(run_dir, st, run_json, "plan")["content"], "Review plan\n")

        # Non-matching prefix file (e.g. docs/design-review.md) must not match role 'design';
        # exact name without suffix (docs/instructions) and alternative suffix (docs/context.txt) do match.
        with tempfile.TemporaryDirectory() as td2:
            rd2 = Path(td2)
            (rd2 / "docs").mkdir()
            (rd2 / "docs" / "design-review.md").write_text("Not design\n", encoding="utf-8")
            (rd2 / "docs" / "context.txt").write_text("Plain context\n", encoding="utf-8")
            (rd2 / "docs" / "instructions").write_text("Raw instructions\n", encoding="utf-8")
            st2 = _make_status(rd2)
            idx2 = build_report_index(rd2, st2, None)
            self.assertIsNone(idx2["artifacts"]["design"])
            self.assertEqual(idx2["artifacts"]["context"]["name"], "context.txt")
            self.assertEqual(idx2["artifacts"]["instructions"]["name"], "instructions")
            self.assertEqual(read_artifact(rd2, st2, None, "context")["content"], "Plain context\n")
            self.assertEqual(read_artifact(rd2, st2, None, "instructions")["content"], "Raw instructions\n")
            with self.assertRaises(RunnerError):
                read_artifact(rd2, st2, None, "design")

    def test_staged_docs_symlinks_are_ignored_and_refused(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            outside = base / "outside"
            outside.mkdir()
            for fname in ("plan.md", "design.md", "context.md", "instructions.md", "handoff.md"):
                (outside / fname).write_text(f"OUTSIDE {fname}\n", encoding="utf-8")

            # Case 1: real docs/ dir containing symlinked files + symlinked handoff.md
            run1 = base / "run1"
            (run1 / "docs").mkdir(parents=True)
            st1 = _make_status(run1, run_kind="delegate")
            (run1 / "handoff.md").symlink_to(outside / "handoff.md")
            for fname in ("plan.md", "design.md", "context.md", "instructions.md"):
                (run1 / "docs" / fname).symlink_to(outside / fname)

            idx1 = build_report_index(run1, st1, {"run_kind": "delegate"})
            for key in ("handoff", "plan", "design", "context", "instructions"):
                self.assertIsNone(idx1["artifacts"][key], key)
                with self.assertRaises(RunnerError, msg=f"expected RunnerError for symlinked {key}"):
                    read_artifact(run1, st1, {"run_kind": "delegate"}, key)

            # Case 2: symlinked docs/ directory pointing outside
            run2 = base / "run2"
            run2.mkdir()
            st2 = _make_status(run2, run_kind="delegate")
            (run2 / "docs").symlink_to(outside)

            idx2 = build_report_index(run2, st2, {"run_kind": "delegate"})
            for key in ("plan", "design", "context", "instructions"):
                self.assertIsNone(idx2["artifacts"][key], key)
                with self.assertRaises(RunnerError, msg=f"expected RunnerError for symlinked docs/ on {key}"):
                    read_artifact(run2, st2, {"run_kind": "delegate"}, key)

    def test_caller_is_run_tab_true_only_in_same_session(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)

            # Case 1: delegate run with worker agent tab w1:t2
            dl_dir = base / "dl"
            dl_dir.mkdir()
            st_dl = _make_status(dl_dir, run_id="dl01", run_kind="delegate")
            st_dl.add_agent("dl01-codex", role="delegate", profile="codex", kind="codex", state="done", tab="w1:t2", pane="w1:p2")
            rj_dl = {"run_kind": "delegate"}

            self.assertIs(build_report_index(dl_dir, st_dl, rj_dl, caller_tab="w1:t2", same_session=True)["caller_is_run_tab"], True)
            self.assertIs(build_report_index(dl_dir, st_dl, rj_dl, caller_tab="w1:t1", same_session=True)["caller_is_run_tab"], False)
            self.assertIs(build_report_index(dl_dir, st_dl, rj_dl, caller_tab="w1:t2", same_session=False)["caller_is_run_tab"], False)
            self.assertIs(build_report_index(dl_dir, st_dl, rj_dl)["caller_is_run_tab"], False)
            self.assertIs(build_report_index(dl_dir, st_dl, rj_dl, caller_tab="", same_session=True)["caller_is_run_tab"], False)

            # Case 2: review run with orchestrator tab w1:t2 and reviewer tab w1:t3
            rv_dir = base / "rv"
            rv_dir.mkdir()
            st_rv = _make_status(rv_dir, run_id="hr01", run_kind="review")
            st_rv.set("orchestrator", {"name": "hr01-orch", "profile": "codex", "kind": "codex", "tab": "w1:t2", "pane": "w1:p2"})
            st_rv.add_agent("hr01-codex", role="reviewer", profile="codex", kind="codex", state="collected", tab="w1:t3", pane="w1:p3")
            rj_rv = {"run_kind": "review"}

            self.assertIs(build_report_index(rv_dir, st_rv, rj_rv, caller_tab="w1:t2", same_session=True)["caller_is_run_tab"], True)
            self.assertIs(build_report_index(rv_dir, st_rv, rj_rv, caller_tab="w1:t3", same_session=True)["caller_is_run_tab"], True)
            self.assertIs(build_report_index(rv_dir, st_rv, rj_rv, caller_tab="w1:t1", same_session=True)["caller_is_run_tab"], False)
            self.assertIs(build_report_index(rv_dir, st_rv, rj_rv, caller_tab="w1:t2", same_session=False)["caller_is_run_tab"], False)
            self.assertIs(build_report_index(rv_dir, st_rv, rj_rv, caller_tab="w1:t3", same_session=False)["caller_is_run_tab"], False)

    def test_candidate_summary_fields_normalization_and_commits_count(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            rv_dir = base / "rv"
            rv_dir.mkdir()
            st_rv = _make_status(
                rv_dir,
                run_id="hr4a1b",
                run_kind="review",
                phase="finished",
                started_at="2026-12-15T11:00:00+00:00",
                finished_at="2026-12-15T12:30:00+00:00",
                closed_at=None,
                branch="feat/tab-names",
                commits=["aaa111", "bbb222"],
                tab_title="  status-title  ",
            )
            rj_rv = {"run_kind": "review", "tab_title": "  tab-names  "}

            summary = candidate_summary(rv_dir, st_rv, rj_rv)
            self.assertEqual(
                summary,
                {
                    "run_kind": "review",
                    "run_id": "hr4a1b",
                    "run_dir": str(rv_dir.resolve()),
                    "tab_title": "tab-names",
                    "phase": "finished",
                    "started_at": "2026-12-15T11:00:00+00:00",
                    "finished_at": "2026-12-15T12:30:00+00:00",
                    "closed_at": None,
                    "branch": "feat/tab-names",
                    "commits_count": 2,
                },
            )

            # Fallback tab_title from status when run_json tab_title is blank; non-list commits -> 0; run_json=None uses status run_kind
            dl_dir = base / "dl"
            dl_dir.mkdir()
            st_dl = _make_status(
                dl_dir,
                run_id="dlg4td",
                run_kind="delegate",
                phase="delegated",
                started_at="2026-12-15T10:00:00+00:00",
                finished_at=None,
                closed_at=None,
                branch=None,
                commits="not-a-list",
                tab_title="  from-status  ",
            )
            dl_summary = candidate_summary(dl_dir, st_dl, {"run_kind": "delegate", "tab_title": "   "})
            self.assertEqual(dl_summary["tab_title"], "from-status")
            self.assertEqual(dl_summary["commits_count"], 0)
            self.assertIsNone(dl_summary["branch"])

            st_dl.set("tab_title", "   \t  ")
            st_dl.set("commits", None)
            st_dl.save()
            dl_summary_none = candidate_summary(dl_dir, st_dl, None)
            self.assertEqual(dl_summary_none["run_kind"], "delegate")
            self.assertIsNone(dl_summary_none["tab_title"])
            self.assertEqual(dl_summary_none["commits_count"], 0)

    def test_select_any_candidate_rules_and_naive_malformed_timestamps(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            self.assertEqual(select_any_candidate([]), (None, []))

            rv_dir = base / "rv"
            dl_dir = base / "dl"
            rv_dir.mkdir()
            dl_dir.mkdir()

            st_rv = _make_status(
                rv_dir,
                run_id="hr0001",
                run_kind="review",
                phase="finished",
                started_at="2026-12-15T12:00:00+00:00",
                finished_at="2026-12-15T13:00:00+00:00",
                closed_at="2026-12-15T13:05:00+00:00",
                tab_title="rev-topic",
                commits=["c1", "c2"],
            )
            st_dl = _make_status(
                dl_dir,
                run_id="dl0001",
                run_kind="delegate",
                phase="delegated",
                started_at="2026-12-15T10:00:00+00:00",
                finished_at=None,
                closed_at=None,
                tab_title="del-topic",
                commits=[],
            )
            rj_rv = {"run_kind": "review", "tab_title": "rev-topic"}
            rj_dl = {"run_kind": "delegate", "tab_title": "del-topic"}

            # Single candidate (closed or unclosed) returns it unambiguously
            self.assertEqual(select_any_candidate([(rv_dir, st_rv, rj_rv)]), (rv_dir.resolve(), []))
            self.assertEqual(select_any_candidate([(dl_dir, st_dl, rj_dl)]), (dl_dir.resolve(), []))

            # 1 unclosed (older delegate) beats 1 newer closed (review)
            selected, cands = select_any_candidate([(rv_dir, st_rv, rj_rv), (dl_dir, st_dl, rj_dl)])
            self.assertEqual(selected, dl_dir.resolve())
            self.assertEqual(cands, [])

            # 2 unclosed -> ambiguous, sorted newest-first
            st_rv.set("closed_at", None)
            st_rv.save()
            selected, cands = select_any_candidate([(dl_dir, st_dl, rj_dl), (rv_dir, st_rv, rj_rv)])
            self.assertIsNone(selected)
            self.assertEqual([c["run_kind"] for c in cands], ["review", "delegate"])
            self.assertEqual(cands[0]["commits_count"], 2)
            self.assertEqual(cands[1]["commits_count"], 0)

            err_text = format_ambiguous_error(cands)
            for needle in (
                "review", "hr0001", "rev-topic", "finished", str(rv_dir.resolve()),
                "delegate", "dl0001", "del-topic", "delegated", str(dl_dir.resolve()),
                "--kind review", "--kind delegate", "--run <dir>",
            ):
                self.assertIn(needle, err_text)

            # Both closed: naive and malformed timestamps fall back to status.json mtime without crashing
            st_rv.set("started_at", "2026-12-15T10:00:00")       # offset-naive
            st_rv.set("finished_at", "not-a-timestamp")          # malformed
            st_rv.set("closed_at", "2026-12-15T13:05:00+00:00")
            st_rv.save()
            st_dl.set("started_at", "2026-12-15T10:00:00")       # offset-naive
            st_dl.set("finished_at", "2026-12-15T11:00:00")      # offset-naive
            st_dl.set("closed_at", "2026-12-15T13:05:00+00:00")
            st_dl.save()
            os.utime(rv_dir / "status.json", (1_700_000_100, 1_700_000_100))
            os.utime(dl_dir / "status.json", (1_700_000_500, 1_700_000_500))

            self.assertEqual(_activity_sort_key(rv_dir, st_rv), (1_700_000_100.0, 1_700_000_100.0, 1_700_000_100.0))
            self.assertEqual(_activity_sort_key(dl_dir, st_dl), (1_700_000_500.0, 1_700_000_500.0, 1_700_000_500.0))
            selected, cands = select_any_candidate([(rv_dir, st_rv, rj_rv), (dl_dir, st_dl, rj_dl)])
            self.assertEqual(selected, dl_dir.resolve())
            self.assertEqual(cands, [])

            # Mixing naive (falls back to mtime) and aware timestamps never raises TypeError
            st_rv.set("started_at", "2026-12-15T10:00:00+00:00")
            st_rv.set("finished_at", "2026-12-15T11:00:00+00:00")
            st_rv.save()
            os.utime(dl_dir / "status.json", (1_700_000_500, 1_700_000_500))  # 2023 < 2026
            selected, _ = select_any_candidate([(rv_dir, st_rv, rj_rv), (dl_dir, st_dl, rj_dl)])
            self.assertEqual(selected, rv_dir.resolve())

    def test_activity_sort_key_uses_valid_started_at_when_finished_at_malformed(self):
        from datetime import datetime

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            rv_dir = base / "rv"
            dl_dir = base / "dl"
            rv_dir.mkdir()
            dl_dir.mkdir()

            started_iso = "2026-12-15T10:00:00+00:00"
            started_ts = datetime.fromisoformat(started_iso).timestamp()

            st_rv = _make_status(
                rv_dir,
                run_id="hr0001",
                run_kind="review",
                phase="finished",
                started_at=started_iso,
                finished_at="not-a-timestamp",
                closed_at="2026-12-15T13:05:00+00:00",
            )
            os.utime(rv_dir / "status.json", (1_700_000_100, 1_700_000_100))
            self.assertEqual(_activity_sort_key(rv_dir, st_rv), (started_ts, started_ts, 1_700_000_100.0))

            # Offset-naive finished_at also falls back to valid aware started_at rather than mtime
            st_rv.set("finished_at", "2026-12-15T11:00:00")
            st_rv.save()
            os.utime(rv_dir / "status.json", (1_700_000_100, 1_700_000_100))
            self.assertEqual(_activity_sort_key(rv_dir, st_rv), (started_ts, started_ts, 1_700_000_100.0))

            # Therefore rv (started 2026-12-15, old mtime 2023) beats dl (started/finished 2025, newer mtime 2024)
            st_dl = _make_status(
                dl_dir,
                run_id="dl0001",
                run_kind="delegate",
                phase="finished",
                started_at="2025-01-01T10:00:00+00:00",
                finished_at="2025-01-01T11:00:00+00:00",
                closed_at="2025-01-01T11:05:00+00:00",
            )
            os.utime(dl_dir / "status.json", (1_735_000_000, 1_735_000_000))
            selected, cands = select_any_candidate([
                (rv_dir, st_rv, {"run_kind": "review"}),
                (dl_dir, st_dl, {"run_kind": "delegate"}),
            ])
            self.assertEqual(selected, rv_dir.resolve())
            self.assertEqual(cands, [])

    def test_build_report_index_falls_back_to_status_run_kind_when_run_json_missing(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            dl_dir = base / "dl"
            dl_dir.mkdir()
            st_dl = _make_status(dl_dir, run_id="dl0001", run_kind="delegate", phase="finished")
            idx_dl = build_report_index(dl_dir, st_dl, None)
            self.assertEqual(idx_dl["run_kind"], "delegate")

            # A run whose files name no run_kind stays a review.
            rv_dir = base / "rv"
            rv_dir.mkdir()
            st_rv = RunStatus.create(rv_dir, run_id="hr0001", repo="/tmp/repo", phase="finished")
            idx_rv = build_report_index(rv_dir, st_rv, None)
            self.assertEqual(idx_rv["run_kind"], "review")


if __name__ == "__main__":
    unittest.main()
