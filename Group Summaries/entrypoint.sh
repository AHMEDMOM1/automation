#!/bin/sh
set -eu

PORT="${PORT:-7860}"
DB_PATH="${FREEAPI_DB_PATH:-/app/server/data/freeapi.db}"
ENC_KEY_FILE="$(dirname "$DB_PATH")/.encryption-key"

mkdir -p "$(dirname "$DB_PATH")" /app/bot/selenium-profile /app/bot/.tmp

if [ -z "${ENCRYPTION_KEY:-}" ]; then
  if [ -f "$ENC_KEY_FILE" ]; then
    ENCRYPTION_KEY="$(tr -d '\r\n' < "$ENC_KEY_FILE")"
  else
    ENCRYPTION_KEY="$(node -e "console.log(require('crypto').randomBytes(32).toString('hex'))")"
    printf '%s' "$ENCRYPTION_KEY" > "$ENC_KEY_FILE"
    chmod 600 "$ENC_KEY_FILE" || true
  fi
  export ENCRYPTION_KEY
fi

FREELM_PID=""
BOT_PID=""

cleanup() {
  if [ -n "$BOT_PID" ] && kill -0 "$BOT_PID" 2>/dev/null; then
    kill "$BOT_PID" 2>/dev/null || true
  fi
  if [ -n "$FREELM_PID" ] && kill -0 "$FREELM_PID" 2>/dev/null; then
    kill "$FREELM_PID" 2>/dev/null || true
  fi
}

trap cleanup INT TERM EXIT

echo "[entrypoint] Starting FreeLLMAPI server on port $PORT..."
(cd /app && exec node /app/server/dist/index.js) &
FREELM_PID=$!

ready=0
i=0
while [ "$i" -lt 60 ]; do
  if ! kill -0 "$FREELM_PID" 2>/dev/null; then
    echo "[entrypoint] ERROR: FreeLLMAPI exited unexpectedly during startup." >&2
    exit 1
  fi
  if curl -fsS "http://127.0.0.1:${PORT}/api/ping" >/dev/null 2>&1; then
    ready=1
    break
  fi
  i=$((i + 1))
  sleep 1
done

if [ "$ready" -ne 1 ]; then
  echo "[entrypoint] ERROR: FreeLLMAPI did not become ready on port $PORT within 60s." >&2
  exit 1
fi
echo "[entrypoint] FreeLLMAPI is ready."

if [ -z "${FREELLMAPI_API_KEY:-}" ] || [ "${AUTO_SYNC_FREELLMAPI_KEY:-false}" = "true" ]; then
  if [ -f "$DB_PATH" ]; then
    DB_API_KEY="$(/app/bot/.venv/bin/python - "$DB_PATH" <<'PY'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
try:
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'unified_api_key'"
    ).fetchone()
    print(row[0] if row and row[0] else "", end="")
finally:
    conn.close()
PY
)"
    if [ -n "$DB_API_KEY" ]; then
      export FREELLMAPI_API_KEY="$DB_API_KEY"
      echo "[entrypoint] Synced FREELLMAPI_API_KEY from container SQLite."
    else
      echo "[entrypoint] WARNING: unified_api_key not found in $DB_PATH." >&2
    fi
  else
    echo "[entrypoint] WARNING: Database file not found at $DB_PATH." >&2
  fi
fi

echo "[entrypoint] Starting Telegram bot..."
/app/bot/.venv/bin/python -u /app/bot/bot.py &
BOT_PID=$!

while true; do
  if ! kill -0 "$FREELM_PID" 2>/dev/null; then
    echo "[entrypoint] ERROR: FreeLLMAPI process stopped." >&2
    exit 1
  fi
  if ! kill -0 "$BOT_PID" 2>/dev/null; then
    echo "[entrypoint] ERROR: Telegram bot process stopped." >&2
    exit 1
  fi
  sleep 2
done
