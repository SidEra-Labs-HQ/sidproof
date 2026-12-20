#!/usr/bin/env bash
# Fetch the pinned llama.cpp build and model unless the cache has them. Hashes are checked either way.
set -euo pipefail
# shellcheck source=action-pins.env
. "$SP_ACTION/scripts/action-pins.env"

matches() { echo "$2  $1" | sha256sum --check --status; }

fetch() { # url, file, sha256
  if [ -f "$2" ] && matches "$2" "$3"; then
    echo "cached: ${2##*/}"
    return
  fi
  echo "downloading $1"
  rm -f "$2"
  curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --connect-timeout 30 --retry 5 --retry-all-errors --output "$2.part" "$1"
  if ! matches "$2.part" "$3"; then
    rm -f "$2.part"
    echo "::error title=SidProof::${2##*/} doesn't match its pinned SHA-256, so it wasn't used."
    exit 1
  fi
  mv "$2.part" "$2"
}

mkdir -p "$SP_CACHE" "$SP_WORK/llama"
fetch "$LLAMA_URL" "$SP_CACHE/llama.tar.gz" "$LLAMA_SHA256"
fetch "$MODEL_URL" "$SP_CACHE/model.gguf" "$MODEL_SHA256"
tar -xzf "$SP_CACHE/llama.tar.gz" -C "$SP_WORK/llama" --strip-components=1
