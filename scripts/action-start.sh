#!/usr/bin/env bash
# Start llama-server on a free local port and wait until the model is loaded.
set -euo pipefail

port=$("$SP_WORK/venv/bin/python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
url="http://127.0.0.1:$port"
log="$SP_WORK/llama-server.log"

nohup "$SP_WORK/llama/llama-server" --model "$SP_CACHE/model.gguf" --alias "$SP_MODEL_NAME" \
  --host 127.0.0.1 --port "$port" --jinja --ctx-size 16384 --parallel 1 --no-ui --offline \
  > "$log" 2>&1 < /dev/null &
pid=$!
echo "$pid" > "$SP_WORK/llama-server.pid"

deadline=$((SECONDS + ${SP_START_TIMEOUT:-300}))
until curl --fail --silent --max-time 5 --output /dev/null "$url/health"; do
  reason=
  kill -0 "$pid" 2> /dev/null || reason="llama-server stopped while starting."
  [ "$SECONDS" -lt "$deadline" ] || reason="llama-server wasn't ready in time."
  if [ -n "$reason" ]; then
    tail -n 50 "$log"
    echo "::error title=SidProof::$reason Its last log lines are above."
    exit 1
  fi
  sleep 1
done
echo "url=$url" >> "$GITHUB_OUTPUT"
echo "$SP_MODEL_NAME is ready at $url"
