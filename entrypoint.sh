#!/usr/bin/env bash
set -e

# Run database migrations with bounded retries
echo "[challenge-entrypoint] Applying Alembic database migrations..."
attempt=1
until alembic upgrade head; do
    if [ "$attempt" -ge 3 ]; then
        echo "[challenge-entrypoint] ERROR: Alembic migrations failed after $attempt attempts." >&2
        exit 1
    fi
    echo "[challenge-entrypoint] Migration attempt $attempt failed; retrying in 2s..." >&2
    attempt=$((attempt + 1))
    sleep 2
done
echo "[challenge-entrypoint] Database migrations applied successfully."

exec "$@"
