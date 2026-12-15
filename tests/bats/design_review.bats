#!/usr/bin/env bats
load helpers

setup() { setup_env; }
teardown() { teardown_env; }

good_design_review() {
  printf '### Strengths\nClear structure.\n### Critical Issues\nNone.\n### Important Issues\nNone.\n### Minor Issues\nNone.\n### Assessment\n**Ready to proceed:** Yes\n**Reasoning:** Solid design.\n' > "$1"
}

@test "design-review: full two-step pipeline through the fake herdr" {
  mkdir -p "$REPO/docs"
  printf '# Architecture Design\n\nDetails.\n' > "$REPO/docs/design.md"
  printf '# Implementation Plan\n\nTask 1.\n' > "$TMP/external-plan.md"

  run "$HR" design-review --json --design docs/design.md --plan "$TMP/external-plan.md" --notes "focus on races"
  [ "$status" -eq 0 ]
  json_has "$output" 'd["run_id"].startswith("dr") and d["reviewers"]==["claude-opus","codex"] and d["is_git"] is True and d["branch"]=="feat" and d["docs"]["design"]["staged"] is None and d["docs"]["plan"]["staged"] is not None'
  if [ -f "$FAKE_HERDR_LOG" ]; then
    [ "$(grep -c '^tab create ' "$FAKE_HERDR_LOG")" -eq 0 ]
  fi

  RUN="$(readlink -f "$(project_dir_of)/latest-design-review")"
  [ -f "$RUN/run.json" ]
  [ -f "$RUN/status.json" ]
  [ -f "$RUN/caller.md" ]
  [ -f "$RUN/prompts/claude-opus.md" ]
  [ -f "$RUN/prompts/codex.md" ]
  grep -q 'focus on races' "$RUN/prompts/codex.md"

  run "$HR" run caller --run "$RUN"
  [ "$status" -eq 0 ]
  json_has "$output" 'd["path"].endswith("/caller.md") and "Phase 3" in d["content"]'

  echo '{"agent_get": {"*-claude-opus": ["working", "done"], "*-codex": ["working", "working", "done"]}}' > "$FAKE_HERDR_SCENARIO"

  run "$HR" run start-reviewers --run "$RUN"
  [ "$status" -eq 0 ]
  json_has "$output" 'all(a["state"]=="working" for a in d["agents"].values()) and len(d["agents"])==2'
  [ "$(grep -c '^tab create ' "$FAKE_HERDR_LOG")" -eq 2 ]
  grep -q 'tab rename w1:t3 dr external: codex ⏳' "$FAKE_HERDR_LOG"

  run "$HR" run wait --checkin 1 --run "$RUN"
  [ "$status" -eq 0 ]
  json_has "$output" 'd["reason"]=="state_change" and d["pending"]==[n for n in d["agents"] if n.endswith("-codex")]'

  good_design_review "$RUN/reviews/claude-opus.md"
  good_design_review "$RUN/reviews/codex.md"
  for i in 1 2 3 4 5; do
    run "$HR" run wait --checkin 1 --run "$RUN"; [ "$status" -eq 0 ]
    run "$HR" run collect --run "$RUN"; [ "$status" -eq 0 ]
    [[ "$output" == *'"pending": []'* ]] && break
  done
  json_has "$output" 'len(d["collected"])==2 and d["pending"]==[] and d["failed"]=={} and d["drift"] is False'
  grep -q 'tab rename w1:t3 dr external: codex ✓' "$FAKE_HERDR_LOG"

  run "$HR" run phase aggregating --run "$RUN"
  [ "$status" -eq 0 ]

  run "$HR" run reviews --run "$RUN"
  [ "$status" -eq 0 ]
  json_has "$output" 'set(d["reviews"].keys())=={"claude-opus", "codex"} and d["missing"]==[] and "Ready to proceed" in d["reviews"]["codex"]["content"]'

  run "$HR" run phase disputed --run "$RUN"
  [ "$status" -eq 0 ]
  run "$HR" run notify --title "herdr-review: нужен ответ" --body "1/1: choice" --sound request --run "$RUN"
  [ "$status" -eq 0 ]

  run "$HR" status --kind design-review
  [ "$status" -eq 0 ]
  [[ "$output" == *"(design-review)"* ]]
  [[ "$output" == *"workdir: $REPO"* ]]
  [[ "$output" == *"branch: feat"* ]]
  [[ "$output" == *"ожидает ответа пользователя"* ]]
  [[ "$output" != *"в панели оркестратора"* ]]

  run "$HR" run autodecide --run "$RUN"
  [ "$status" -eq 0 ]
  json_has "$output" 'd["autodecide"] is True and d["was"] is False'

  printf '# Final Design Review Report\n\nAll resolved.\n' > "$TMP/report-src.md"
  run "$HR" run finish --report-file "$TMP/report-src.md" --run "$RUN"
  [ "$status" -eq 0 ]
  json_has "$output" 'd["phase"]=="finished" and d["reviews"]==2 and d["report"].endswith("/report.md")'
  [ -f "$RUN/report.md" ]
  grep -q 'All resolved.' "$RUN/report.md"
  grep -q 'notification show herdr-review: дизайн-ревью готово --body external: отзывов 2 --sound done' "$FAKE_HERDR_LOG"

  run "$HR" status --kind design-review --json
  [ "$status" -eq 0 ]
  json_has "$output" 'd["run_kind"]=="design-review" and d["phase"]=="finished"'

  run "$HR" status --kind design-review
  [ "$status" -eq 0 ]
  [[ "$output" == *"phase: finished"* ]]
  [[ "$output" != *"None → None"* ]]

  run "$HR" close --kind design-review --json
  [ "$status" -eq 0 ]
  json_has "$output" 'len(d["closed"])==2 and d["failed"]=={}'
}

@test "design-review: non-git workspace runs end-to-end" {
  NONGIT="$TMP/notes-workspace"
  mkdir -p "$NONGIT"
  cd "$NONGIT"
  printf '# Draft Proposal\n\nIdea.\n' > "$NONGIT/draft.md"

  run "$HR" design-review --json --draft-file draft.md --reviewers codex
  [ "$status" -eq 0 ]
  json_has "$output" 'd["run_id"].startswith("dr") and d["is_git"] is False and d["branch"] is None'
  RUN="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["run_dir"])' "$output")"

  echo '{"agent_get": {"*-codex": ["done"]}}' > "$FAKE_HERDR_SCENARIO"

  run "$HR" run start-reviewers --run "$RUN"
  [ "$status" -eq 0 ]
  good_design_review "$RUN/reviews/codex.md"

  run "$HR" run wait --checkin 1 --run "$RUN"
  [ "$status" -eq 0 ]
  run "$HR" run collect --run "$RUN"
  [ "$status" -eq 0 ]
  json_has "$output" 'len(d["collected"])==1 and d["pending"]==[] and d["drift"] is False and d["drift_status"]==""'

  run "$HR" run finish --run "$RUN"
  [ "$status" -eq 0 ]
  json_has "$output" 'd["phase"]=="finished" and d["reviews"]==1'

  run "$HR" status --kind design-review
  [ "$status" -eq 0 ]
  [[ "$output" == *"(design-review)"* ]]
  [[ "$output" == *"workdir: "* ]]
  [[ "$output" != *"branch:"* ]]
  [[ "$output" != *"None → None"* ]]

  run "$HR" close --kind design-review --json
  [ "$status" -eq 0 ]
  json_has "$output" 'len(d["closed"])==1 and d["failed"]=={}'
}
