#!/bin/sh
set -e

echo "[entrypoint] running migrations..."
alembic upgrade head

echo "[entrypoint] starting server..."
exec uvicorn app.main:app \
    --host 0.0.0.0 \
    --port 8000 \
    --workers "${UVICORN_WORKERS:-1}" \
    --proxy-headers \
    --forwarded-allow-ips='*'
