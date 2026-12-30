#!/usr/bin/env bash
# Quick smoke test: launches the relay in the background, hits it
# with a one-shot Python script, and tears it down. Use this after
# installing deps to confirm the wiring works before the real run.
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${PORT:-9333}"
LOG="$(mktemp -t hermes-bridge-smoke.XXXXXX.log)"

echo "starting relay on :$PORT (log: $LOG)…"
( cd "$HERE" && python3 relay/server.py --port "$PORT" --quiet ) >"$LOG" 2>&1 &
PID=$!
trap 'kill $PID 2>/dev/null || true' EXIT

# Wait for socket
for _ in $(seq 1 30); do
  if (echo > /dev/tcp/127.0.0.1/"$PORT") 2>/dev/null; then break; fi
  sleep 0.1
done

echo "sending ping…"
python3 - <<'PY'
import sys, json
sys.path.insert(0, ".")
from relay.client import Bridge
b = Bridge(f"ws://127.0.0.1:{int(__import__('os').environ.get('PORT', 9333))}")
print(json.dumps(b.ping(), indent=2))
print("commands available:", json.dumps(b.list_commands(), indent=2))
b.close()
PY

echo "smoke test OK"
echo "relay log: $LOG"
