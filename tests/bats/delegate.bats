#!/usr/bin/env bats
load helpers

setup() { setup_env; }
teardown() { teardown_env; }

@test "delegate: full pipeline, clean env, finish keeps tab open, close requires explicit target" {
  cat > "$XDG_CONFIG_HOME/herdr-review/config.yaml" <<EOF
profiles:
  claude-opus: {kind: claude, args: [--model, opus], env: {SECRET_TOKEN: s3cret-value}}
  codex: {kind: codex, args: [-m, gpt-5.5]}
presets:
  default: {reviewers: [claude-opus, codex], orchestrator: claude-opus, fixer: claude-opus}
settings: {runs_dir: $TMP/runs, checkin_sec: 1, close_agents_on_finish: true}
EOF
  chmod 600 "$XDG_CONFIG_HOME/herdr-review/config.yaml"

  mkdir -p "$REPO/docs"
  printf '# Plan\n\nTask 1.\n' > "$REPO/docs/plan.md"
  printf '# Design\n\nSpec.\n' > "$REPO/docs/design.md"

  run "$HR" delegate --json --profile claude-opus --mode subagent --plan docs/plan.md --design docs/design.md
  [ "$status" -eq 0 ]
  json_has "$output" 'd["run_id"].startswith("dl") and d["mode"]=="subagent" and d["skill"]=="superpowers:subagent-driven-development" and d["tab"]=="w1:t2" and d["pane"]=="w1:p2"'

  RUN="$(readlink -f "$(project_dir_of)/latest-delegate")"
  [ -f "$RUN/run.json" ]
  [ -f "$RUN/status.json" ]
  [ -f "$RUN/handoff.md" ]

  # Clean interactive tab env: must NOT include HERDR_REVIEW_RUN, HERDR_REVIEW_AGENT, or GIT_OPTIONAL_LOCKS
  TAB_LINE="$(grep '^tab create ' "$FAKE_HERDR_LOG")"
  [[ "$TAB_LINE" == *"--label dl: feat"* ]]
  [[ "$TAB_LINE" == *"SECRET_TOKEN=s3cret-value"* ]]
  [[ "$TAB_LINE" != *"HERDR_REVIEW_RUN="* ]]
  [[ "$TAB_LINE" != *"HERDR_REVIEW_AGENT="* ]]
  [[ "$TAB_LINE" != *"GIT_OPTIONAL_LOCKS="* ]]
  [ "$(grep -c 's3cret-value' "$RUN/runner.log")" -eq 0 ]
  [ "$(grep -c 's3cret-value' "$RUN/run.json")" -eq 0 ]
  [ "$(grep -c 's3cret-value' "$RUN/handoff.md")" -eq 0 ]

  # Read-only live status overlay for delegated phase (must not modify status.json)
  echo '{"agent_get": {"*-claude-opus": ["blocked"]}}' > "$FAKE_HERDR_SCENARIO"
  STATUS_BEFORE="$(cat "$RUN/status.json")"
  run "$HR" status --kind delegate
  [ "$status" -eq 0 ]
  [[ "$output" == *"(delegate: subagent)"* ]]
  [[ "$output" == *"phase: delegated"* ]]
  [[ "$output" == *"blocked"* ]]
  [ "$(cat "$RUN/status.json")" = "$STATUS_BEFORE" ]

  run "$HR" status --kind delegate --json
  [ "$status" -eq 0 ]
  json_has "$output" 'd["run_kind"]=="delegate" and list(d["agents"].values())[0]["state"]=="blocked"'
  [ "$(cat "$RUN/status.json")" = "$STATUS_BEFORE" ]

  # Request notification sets delegate waiting message and relabels worker tab
  run "$HR" run notify --title "herdr-review: нужен ответ" --body "Question" --sound request --run "$RUN"
  [ "$status" -eq 0 ]
  grep -q 'tab rename w1:t2 dl: feat ❓' "$FAKE_HERDR_LOG"
  run "$HR" status --kind delegate
  [ "$status" -eq 0 ]
  [[ "$output" == *"ожидает ответа пользователя во вкладке делегата"* ]]

  # Commit work and finish: delegated tab MUST stay open even with close_agents_on_finish: true
  echo implemented > "$REPO/a.txt"
  git -C "$REPO" commit -q -am "delegated change"
  HEAD_FULL="$(git -C "$REPO" rev-parse HEAD)"

  run "$HR" run finish --run "$RUN"
  [ "$status" -eq 0 ]
  json_has "$output" "d['phase']=='finished' and len(d['commits'])==1 and '$HEAD_FULL'.startswith(d['commits'][0]) and d['closed']==[]"
  grep -q 'tab rename w1:t2 dl: feat ✓' "$FAKE_HERDR_LOG"
  grep -q 'notification show herdr-review: план выполнен --body feat (claude-opus): готово, коммитов 1 --sound done' "$FAKE_HERDR_LOG"
  [ "$(grep -c '^tab close ' "$FAKE_HERDR_LOG")" -eq 0 ]

  # Implicit close with HERDR_REVIEW_RUN pointing at delegate run MUST refuse with zero tab closes
  HERDR_REVIEW_RUN="$RUN" run "$HR" close
  [ "$status" -eq 1 ]
  [[ "$output" == *"--kind delegate"* ]]
  [ "$(grep -c '^tab close ' "$FAKE_HERDR_LOG")" -eq 0 ]

  # Explicit --kind delegate close succeeds
  run "$HR" close --kind delegate --json
  [ "$status" -eq 0 ]
  json_has "$output" 'd["closed"]==["w1:t2"] and d["failed"]=={}'
}

@test "delegate: run fail gate-failure flow" {
  mkdir -p "$REPO/docs"
  printf '# Plan\n\nTask 1.\n' > "$REPO/docs/plan.md"

  run "$HR" delegate --json --profile codex --mode native --plan docs/plan.md --instructions "Follow strictly"
  [ "$status" -eq 0 ]
  json_has "$output" 'd["mode"]=="native" and d["skill"]=="superpowers:executing-plans"'
  RUN="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["run_dir"])' "$output")"
  AGENT="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["agent"])' "$output")"

  run "$HR" run fail "$AGENT" --reason "superpowers unavailable: superpowers:executing-plans" --run "$RUN"
  [ "$status" -eq 0 ]
  json_has "$output" 'd["state"]=="failed" and d["phase"]=="failed"'
  grep -q 'tab rename w1:t2 dl: feat ✗' "$FAKE_HERDR_LOG"
  grep -q 'notification show herdr-review: ошибка делегирования' "$FAKE_HERDR_LOG"

  run "$HR" status --kind delegate
  [ "$status" -eq 0 ]
  [[ "$output" == *"(delegate: native)"* ]]
  [[ "$output" == *"phase: failed"* ]]
  [[ "$output" == *"superpowers unavailable"* ]]

  # Explicit path close works on failed delegate run
  run "$HR" close "$RUN" --json
  [ "$status" -eq 0 ]
  json_has "$output" 'd["closed"]==["w1:t2"] and d["failed"]=={}'
}

@test "delegate: close leaves tab open when label matches but pane has another run's terminal_id" {
  mkdir -p "$REPO/docs"
  printf '# Plan\n\nTask 1.\n' > "$REPO/docs/plan.md"

  run "$HR" delegate --json --profile codex --mode native --plan docs/plan.md --title same-topic
  [ "$status" -eq 0 ]
  json_has "$output" 'd["tab"]=="w1:t2" and d["pane"]=="w1:p2"'
  RUN1="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["run_dir"])' "$output")"

  run "$HR" delegate --json --profile codex --mode native --plan docs/plan.md --title same-topic
  [ "$status" -eq 0 ]
  json_has "$output" 'd["tab"]=="w1:t3" and d["pane"]=="w1:p3"'
  RUN2="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["run_dir"])' "$output")"

  run "$HR" run finish --run "$RUN1"
  [ "$status" -eq 0 ]
  run "$HR" run finish --run "$RUN2"
  [ "$status" -eq 0 ]

  echo '{"terminals": {"w1:p2": "term_fake_3"}}' > "$FAKE_HERDR_SCENARIO"
  run "$HR" close --run "$RUN1" --json
  [ "$status" -eq 0 ]
  json_has "$output" 'd["left_open"]==["w1:t2"] and d["closed"]==[] and d["failed"]=={}'
  [ "$(grep -c 'tab close w1:t2' "$FAKE_HERDR_LOG")" -eq 0 ]

  echo '{"terminals": {"w1:p2": "term_after_restart"}}' > "$FAKE_HERDR_SCENARIO"
  run "$HR" close --run "$RUN1" --json
  [ "$status" -eq 0 ]
  json_has "$output" 'd["closed"]==["w1:t2"] and d["left_open"]==[] and d["failed"]=={}'
}

@test "delegate: agy launch starts cleanly with sensor and run prompt keeps label without hourglass" {
  printf '#!/bin/sh\nexit 0\n' > "$TMP/bin/agy"; chmod +x "$TMP/bin/agy"
  cat > "$XDG_CONFIG_HOME/herdr-review/config.yaml" <<EOF
profiles:
  agy-dl: {kind: agy, args: [--mode, auto]}
presets:
  default: {reviewers: [agy-dl], orchestrator: agy-dl, fixer: agy-dl}
settings: {runs_dir: $TMP/runs, checkin_sec: 1}
EOF
  chmod 600 "$XDG_CONFIG_HOME/herdr-review/config.yaml"
  mkdir -p "$REPO/docs"
  printf '# Plan\n\nTask 1.\n' > "$REPO/docs/plan.md"

  run "$HR" delegate --json --profile agy-dl --mode subagent --plan docs/plan.md
  [ "$status" -eq 0 ]
  json_has "$output" 'd["phase"]=="delegated" and d["kind"]=="agy" and d["tab_label"]=="dl: feat"'
  RUN="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["run_dir"])' "$output")"
  AGENT="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["agent"])' "$output")"
  TAB="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["tab"])' "$output")"
  [ -f "$RUN/agy/$AGENT.state.json" ]

  # Re-prompting the delegate succeeds via incremented fake sensor seq and keeps tab label without hourglass
  run "$HR" run prompt "$AGENT" --run "$RUN"
  [ "$status" -eq 0 ]
  json_has "$output" 'd["state"]=="working" and "held" not in d'
  grep -q "^tab rename $TAB dl: feat$" "$FAKE_HERDR_LOG"
  [ "$(grep -c '⏳' "$FAKE_HERDR_LOG")" -eq 0 ]

  # Mid-test agy_sensor.prompt list starts at index 0 after default {} prompts
  cat > "$FAKE_HERDR_SCENARIO" <<EOF
{"agy_sensor": {"$AGENT": {"prompt": [{"agent_state": "error"}, "working"]}}}
EOF
  run "$HR" run prompt "$AGENT" --run "$RUN"
  [ "$status" -eq 0 ]
  json_has "$output" 'd["state"]=="failed" and d["reason"]=="agy entered error state after prompt"'
  run "$HR" run prompt "$AGENT" --run "$RUN"
  [ "$status" -eq 0 ]
  json_has "$output" 'd["state"]=="working" and d["reason"] is None'
  echo '{}' > "$FAKE_HERDR_SCENARIO"

  # Real herdr-review sensor overwrites fake seq and blocks run prompt while confirmation is pending
  cmd="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["statusLine"]["command"])' "$RUN/agy/$AGENT.settings.json")"
  echo '{"agent_state": "tool_use", "tool_confirmation_pending": true, "context_window": {"context_window_size": 1000000}}' | sh -c "$cmd"
  PROMPTS_BEFORE="$(grep -c "^agent prompt $AGENT " "$FAKE_HERDR_LOG")"
  run "$HR" run prompt "$AGENT" --run "$RUN"
  [ "$status" -eq 0 ]
  json_has "$output" 'd["held"]=="agy waits for a confirmation" and d["state"]=="blocked"'
  [ "$(grep -c "^agent prompt $AGENT " "$FAKE_HERDR_LOG")" -eq "$PROMPTS_BEFORE" ]
  grep -q "^tab rename $TAB dl: feat ❓$" "$FAKE_HERDR_LOG"

  # Closing the tab evicts the started agent so live status sees gone
  "$HERDR_BIN" tab close "$TAB" >/dev/null
  run "$HR" status --kind delegate --json
  [ "$status" -eq 0 ]
  json_has "$output" "d['agents']['$AGENT']['state']=='gone'"
}
