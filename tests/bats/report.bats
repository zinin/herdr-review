#!/usr/bin/env bats
load helpers

setup() { setup_env; }
teardown() { teardown_env; }

@test "report: no runs yet" {
  run "$HR" report
  [ "$status" -eq 1 ]
  [[ "$output" == *"no runs"* ]]
}

@test "report: invalid flags exit 2" {
  run "$HR" report --kind bogus
  [ "$status" -eq 2 ]

  run "$HR" report --artifact issues --review codex
  [ "$status" -eq 2 ]
}

@test "report: fallback before report.md exists" {
  run "$HR" launch --json
  [ "$status" -eq 0 ]
  RUN="$(run_dir_of)"

  run "$HR" report
  [ "$status" -eq 0 ]
  [[ "$output" == *"report.md ещё не создан"* ]]
  [[ "$output" == *"dir: $RUN"* ]]
}

@test "report: artifacts, reviews, decisions_expected, and read-only outside herdr" {
  run "$HR" launch --json
  [ "$status" -eq 0 ]
  RUN="$(run_dir_of)"

  cat > "$RUN/report.md" <<'EOF'
# Final Review Report

All issues resolved.
EOF
  cat > "$RUN/issues.md" <<'EOF'
| # | Severity | Title |
|---|---|---|
| 1 | Critical | Race condition |
EOF
  cat > "$RUN/decisions.md" <<'EOF'
## [Спорное 1/1] #1 Race condition
### Итог
Keep the mutex guard.
EOF
  printf 'Auto fixes applied cleanly.\n' > "$RUN/fix-auto-report.md"
  cat > "$RUN/fix-auto.md" <<'EOF'
## Fixes to apply
- Fix mutex ordering

## Files changed during the review
BOILERPLATE_SHOULD_BE_STRIPPED
EOF
  mkdir -p "$RUN/reviews"
  good_review "$RUN/reviews/codex.md"

  STATUS_SHA="$(sha256sum "$RUN/status.json" | awk '{print $1}')"
  LOG_SHA="$(sha256sum "$RUN/runner.log" | awk '{print $1}')"
  HERDR_LINES="$(wc -l < "$FAKE_HERDR_LOG")"

  # Deterministically test decisions_expected with controlled orchestrator.md contents.
  printf '# Orchestrator\n- What was implemented: Phase 5 decisions.md persistence\n' > "$RUN/orchestrator.md"
  run "$HR" report --json
  [ "$status" -eq 0 ]
  json_has "$output" 'd["decisions_expected"] is False'

  printf '# Orchestrator\n**Decision log (`/run/decisions.md`).** Always append to the end of `/run/decisions.md`.\n' > "$RUN/orchestrator.md"
  run "$HR" report --json
  [ "$status" -eq 0 ]
  json_has "$output" 'd["decisions_expected"] is True and d["run_kind"]=="review" and d["artifacts"]["report"]["name"]=="report.md" and d["artifacts"]["issues"]["name"]=="issues.md" and d["artifacts"]["decisions"]["name"]=="decisions.md" and [x["id"] for x in d["artifacts"]["fix_reports"]]==["auto"] and [x["id"] for x in d["artifacts"]["fix_tasks"]]==["auto"] and [x["profile"] for x in d["artifacts"]["reviews"]]==["codex"]'

  run "$HR" report
  [ "$status" -eq 0 ]
  [[ "$output" == *"# Final Review Report"* ]]
  [[ "$output" == *"All issues resolved."* ]]

  run "$HR" report --artifact decisions
  [ "$status" -eq 0 ]
  [[ "$output" == *"Keep the mutex guard."* ]]

  run "$HR" report --artifact fix-tasks
  [ "$status" -eq 0 ]
  [[ "$output" == *"Fix mutex ordering"* ]]
  [[ "$output" != *"BOILERPLATE_SHOULD_BE_STRIPPED"* ]]

  run "$HR" report --review codex
  [ "$status" -eq 0 ]
  [[ "$output" == *"**Ready to merge:** Yes"* ]]

  run "$HR" report --review codex --json
  [ "$status" -eq 0 ]
  json_has "$output" '"codex" in d["reviews"] and "Ready to merge" in d["reviews"]["codex"]["content"]'

  # Read-only outside herdr: unset HERDR_ENV and herdr vars; report still works without touching herdr or files.
  unset HERDR_ENV HERDR_WORKSPACE_ID HERDR_TAB_ID HERDR_PANE_ID HERDR_SESSION HERDR_SOCKET_PATH
  run "$HR" report
  [ "$status" -eq 0 ]
  [[ "$output" == *"# Final Review Report"* ]]

  run "$HR" report "$RUN" --json
  [ "$status" -eq 0 ]
  json_has "$output" 'd["decisions_expected"] is True and d["artifacts"]["decisions"]["name"]=="decisions.md"'

  # Runtime error paths exit 1
  run "$HR" report "$RUN" --artifact nonexistent
  [ "$status" -eq 1 ]

  run "$HR" report "$RUN" --review ../run
  [ "$status" -eq 1 ]

  run "$HR" report "$RUN" --kind design-review
  [ "$status" -eq 1 ]

  # Verify strict read-only invariants: no new herdr calls, status.json and runner.log untouched.
  [ "$(wc -l < "$FAKE_HERDR_LOG")" -eq "$HERDR_LINES" ]
  [ "$(sha256sum "$RUN/status.json" | awk '{print $1}')" = "$STATUS_SHA" ]
  [ "$(sha256sum "$RUN/runner.log" | awk '{print $1}')" = "$LOG_SHA" ]
}

@test "report --kind any: resolves single, detects ambiguity, preserves bare review default" {
  # status and close must NOT accept --kind any
  run "$HR" status --kind any
  [ "$status" -eq 2 ]
  run "$HR" close --kind any
  [ "$status" -eq 2 ]

  # Before any runs exist
  run "$HR" report --kind any
  [ "$status" -eq 1 ]
  [[ "$output" == *"no review or delegate runs"* ]]

  # Launch only a delegate run
  mkdir -p "$REPO/docs"
  printf '# Plan\n\nTask 1.\n' > "$REPO/docs/plan.md"
  run "$HR" delegate --json --profile codex --mode subagent --plan docs/plan.md --title "del-task"
  [ "$status" -eq 0 ]
  DL_RUN="$(readlink -f "$(project_dir_of)/latest-delegate")"

  # Bare `report` still resolves review-only (fails when only delegate exists)
  run "$HR" report
  [ "$status" -eq 1 ]
  [[ "$output" == *"no runs"* ]]

  # `report --kind any --json` resolves the sole delegate run
  run "$HR" report --kind any --json
  [ "$status" -eq 0 ]
  json_has "$output" '"ambiguous" not in d and d["run_kind"]=="delegate" and d["tab_title"]=="del-task" and d["run_dir"]=="'"$DL_RUN"'"'

  # Now also launch a code review -> both review and delegate are unclosed
  run "$HR" launch --json --title "rev-task"
  [ "$status" -eq 0 ]
  RV_RUN="$(run_dir_of)"

  # Bare `report --json` still resolves review directly (not ambiguous)
  run "$HR" report --json
  [ "$status" -eq 0 ]
  json_has "$output" '"ambiguous" not in d and d["run_kind"]=="review" and d["run_dir"]=="'"$RV_RUN"'"'

  # `report --kind any --json` exits 0 with ambiguous: true and both candidates
  run "$HR" report --kind any --json
  [ "$status" -eq 0 ]
  json_has "$output" 'd["ambiguous"] is True and len(d["candidates"])==2 and {c["run_kind"] for c in d["candidates"]}=={"review","delegate"} and {c["tab_title"] for c in d["candidates"]}=={"rev-task","del-task"}'

  # Non-JSON and --artifact on ambiguous `--kind any` exit 1 listing both candidates
  run "$HR" report --kind any
  [ "$status" -eq 1 ]
  [[ "$output" == *"rev-task"* ]]
  [[ "$output" == *"del-task"* ]]
  [[ "$output" == *"--kind review"* ]]
  [[ "$output" == *"--kind delegate"* ]]

  run "$HR" report --kind any --artifact report --json
  [ "$status" -eq 1 ]
  [[ "$output" == *"--kind review"* ]]

  # Explicit --run disambiguates `--kind any`
  run "$HR" report --kind any --run "$DL_RUN" --json
  [ "$status" -eq 0 ]
  json_has "$output" '"ambiguous" not in d and d["run_kind"]=="delegate" and d["run_dir"]=="'"$DL_RUN"'"'

  # Closing the review run makes the unclosed delegate unambiguous again
  run "$HR" run finish --run "$RV_RUN"
  [ "$status" -eq 0 ]
  run "$HR" close --run "$RV_RUN" --json
  [ "$status" -eq 0 ]

  run "$HR" report --kind any --json
  [ "$status" -eq 0 ]
  json_has "$output" '"ambiguous" not in d and d["run_kind"]=="delegate" and d["run_dir"]=="'"$DL_RUN"'"'
}
