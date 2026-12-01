# syntax=docker/dockerfile:1.7

FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH
WORKDIR /app


FROM base AS builder
RUN python -m venv "$VIRTUAL_ENV"
COPY requirements.txt .
RUN pip install -r requirements.txt


# Test image: runtime deps + dev tooling + tests. Used by `docker compose --profile test`.
FROM builder AS test
COPY requirements-dev.txt .
RUN pip install -r requirements-dev.txt
COPY . .
CMD ["pytest"]


FROM base AS runtime
RUN groupadd --system app && useradd --system --gid app --no-create-home app \
    && mkdir -p /tmp/prometheus && chown app:app /tmp/prometheus
COPY --from=builder /opt/venv /opt/venv
COPY alembic.ini gunicorn.conf.py ./
COPY alembic ./alembic
COPY app ./app
COPY --chmod=755 docker/entrypoint.sh /usr/local/bin/entrypoint.sh

USER app
EXPOSE 8000
ENV RUN_MIGRATIONS=true \
    PROMETHEUS_MULTIPROC_DIR=/tmp/prometheus

HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=2)"]

# Gunicorn forwards SIGTERM to workers, which drain in-flight requests before exiting.
STOPSIGNAL SIGTERM
ENTRYPOINT ["entrypoint.sh"]
CMD ["serve"]
