#!/bin/sh
set -eu

if [ "${1:-}" = "serve" ]; then
    if [ "${RUN_MIGRATIONS:-true}" = "true" ]; then
        echo '{"level":"INFO","logger":"entrypoint","message":"applying database migrations"}'
        alembic upgrade head
    fi

    # Per-process metric files from a previous run would be double counted.
    if [ -n "${PROMETHEUS_MULTIPROC_DIR:-}" ]; then
        rm -rf "${PROMETHEUS_MULTIPROC_DIR:?}"/*
        mkdir -p "$PROMETHEUS_MULTIPROC_DIR"
    fi

    exec gunicorn app.main:app --config /app/gunicorn.conf.py
fi

exec "$@"
