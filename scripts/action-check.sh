#!/usr/bin/env bash
# Action step 1: check every input before anything is downloaded, and pass on clean values.
set -euo pipefail

fail() { echo "::error title=SidProof::$1"; exit 1; }

[ "${RUNNER_OS:-}" = Linux ] || fail "This action needs a Linux runner."
for value in "$SP_SUITE" "$SP_BASELINE" "$SP_RUNS" "$SP_MODEL_URL" "$SP_MODEL_NAME" "$SP_RESULTS_DIR"; do
  case "$value" in *$'\n'* | *$'\r'*) fail "Inputs can't contain line breaks." ;; esac
done

cd "$GITHUB_WORKSPACE"
[ -f "$SP_SUITE" ] || fail "The suite file doesn't exist. Is there a checkout step before this one?"
[ -z "$SP_BASELINE" ] || [ -f "$SP_BASELINE" ] || fail "The baseline file doesn't exist."
[[ "$SP_RUNS" =~ ^[1-9][0-9]?$ ]] || fail "runs must be a number from 1 to 99."
[ -n "$SP_RESULTS_DIR" ] || fail "results-dir can't be empty."

if [ -n "$SP_MODEL_URL" ]; then
  bundled=false
  [[ "$SP_MODEL_URL" =~ ^https?://[^[:space:]]+$ ]] || fail "model-url must start with http:// or https://."
  [[ "$SP_MODEL_NAME" =~ ^[A-Za-z0-9._:/@+-]+$ ]] ||
    fail "model-url needs a model-name made of letters, digits and . _ : / @ + -"
  name=$SP_MODEL_NAME
  url=${SP_MODEL_URL%/}
  url=${url%/v1} # SidProof adds /v1 itself
  key=
else
  bundled=true
  [ -z "$SP_MODEL_NAME" ] || fail "model-name only goes with model-url. The bundled model has its own name."
  [ "${RUNNER_ARCH:-}" = X64 ] || fail "The bundled model needs an x64 runner. On other runners, set model-url."
  # shellcheck source=action-pins.env
  . "$SP_ACTION/scripts/action-pins.env"
  name=$MODEL_NAME
  url=
  key="sidproof-${LLAMA_SHA256:0:16}-${MODEL_SHA256:0:16}"
fi

docker info --format '{{.ServerVersion}}' > /dev/null || fail "Docker isn't reachable. The sandbox needs it."

# A folder per call, so a job can use the action more than once.
work=$(mktemp -d "$RUNNER_TEMP/sidproof-XXXXXXXX")
{
  echo "work=$work"
  echo "bundled=$bundled"
  echo "cache-key=$key"
  echo "model-name=$name"
  echo "model-url=$url"
  echo "suite=$(realpath -- "$SP_SUITE")"
  echo "baseline=$([ -z "$SP_BASELINE" ] || realpath -- "$SP_BASELINE")"
  echo "results-dir=$(realpath -m -- "$SP_RESULTS_DIR")"
} >> "$GITHUB_OUTPUT"
