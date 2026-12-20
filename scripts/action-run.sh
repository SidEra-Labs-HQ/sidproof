#!/usr/bin/env bash
# Run the suite, compare with the baseline if there is one, then write the summary and outputs.
set -euo pipefail

fail() { echo "::error title=SidProof::$1"; exit 1; }
python="$SP_WORK/venv/bin/python"
sidproof="$SP_WORK/venv/bin/sidproof"

# Text from the server or the model could look like a workflow command, so commands are off meanwhile.
quietly() {
  local token status=0
  token=$("$python" -c 'import secrets; print(secrets.token_hex(16))')
  echo "::stop-commands::$token"
  "$@" || status=$?
  echo "::$token::"
  return "$status"
}

out=$(mktemp -d "$SP_WORK/out-XXXXXXXX")
ran=0
quietly "$sidproof" run "$SP_SUITE" --model "$SP_MODEL_NAME=$SP_MODEL_URL" --runs "$SP_RUNS" --out "$out" || ran=$?

results=("$out"/*.json)
{ [ "${#results[@]}" -eq 1 ] && [ -f "${results[0]}" ]; } ||
  fail "sidproof run wrote no result (exit $ran). See the log above."
result=${results[0]}

compared=0
if [ -n "$SP_BASELINE" ]; then
  quietly "$sidproof" compare "$SP_BASELINE" "$result" --markdown "$SP_WORK/compare.md" || compared=$?
fi

mkdir -p "$SP_RESULTS_DIR"
cp "$result" "${result%.json}.md" "$SP_RESULTS_DIR/"
json="$SP_RESULTS_DIR/${result##*/}"
echo "json=$json" >> "$GITHUB_OUTPUT"

# Fails when every task broke before the model could answer: that run measured nothing.
measured=0
"$python" -I "$SP_ACTION/scripts/action_report.py" "$json" "$SP_WORK/compare.md" || measured=$?

# It writes its results and then exits 2 when the model endpoint failed on any task.
[ "$ran" -eq 0 ] || fail "The model endpoint failed on at least one task (exit $ran), so this result says little about the server."
case "$compared" in
  0) ;;
  1) fail "Regression: a task that used to pass now fails, or there is a new safety finding. See the job summary." ;;
  2) fail "The baseline can't be compared with this run. See the log above." ;;
  *) fail "sidproof compare failed (exit $compared). See the log above." ;;
esac
[ "$measured" -eq 0 ] || exit 1
