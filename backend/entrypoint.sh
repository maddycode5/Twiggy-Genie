#!/bin/sh
set -eu

if [ "${RUN_MIGRATIONS:-false}" = "true" ]; then
  echo "[startup] Running Alembic migrations..."
  alembic -c backend/alembic.ini upgrade head
fi

if [ "${RUN_SEED:-false}" = "true" ]; then
  echo "[startup] Running idempotent dataset seeder..."
  python -m app.db.seed
fi

PORT="${PORT:-${BACKEND_PORT:-8000}}"
echo "[startup] Starting Twiggy Genie API + /mcp on 0.0.0.0:${PORT}"
exec uvicorn app.main:app \
  --app-dir backend \
  --host 0.0.0.0 \
  --port "${PORT}" \
  --proxy-headers \
  --forwarded-allow-ips="${FORWARDED_ALLOW_IPS:-*}"
