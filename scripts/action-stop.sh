#!/usr/bin/env bash
# Stop the llama-server this action started, if it is still running.
set -uo pipefail

[ -f "$SP_WORK/llama-server.pid" ] || exit 0
pid=$(cat "$SP_WORK/llama-server.pid")
kill "$pid" 2> /dev/null || exit 0
for _ in $(seq 20); do
  kill -0 "$pid" 2> /dev/null || exit 0
  sleep 0.5
done
kill -9 "$pid" 2> /dev/null || true
