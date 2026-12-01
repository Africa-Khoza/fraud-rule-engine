"""Gunicorn process manager settings for the container.

Gunicorn supervises the Uvicorn workers: it restarts crashed or hung workers, recycles
them periodically, and drains in-flight requests on SIGTERM. Every value can be overridden
through the environment.
"""

import multiprocessing
import os

from prometheus_client import multiprocess

bind = f"0.0.0.0:{os.getenv('PORT', '8000')}"
worker_class = "app.workers.AppUvicornWorker"
workers = int(os.getenv("WEB_CONCURRENCY", str(min(multiprocessing.cpu_count(), 4))))

# A worker that stops heart-beating (e.g. a blocked event loop) is killed and replaced.
timeout = int(os.getenv("WORKER_TIMEOUT", "30"))
# On SIGTERM, stop accepting connections and give in-flight requests this long to finish.
graceful_timeout = int(os.getenv("GRACEFUL_TIMEOUT", "25"))
keepalive = int(os.getenv("KEEPALIVE", "5"))
backlog = int(os.getenv("BACKLOG", "2048"))

# Recycle workers to bound the impact of slow memory leaks; jitter avoids synchronised restarts.
max_requests = int(os.getenv("MAX_REQUESTS", "20000"))
max_requests_jitter = int(os.getenv("MAX_REQUESTS_JITTER", "2000"))

forwarded_allow_ips = os.getenv("FORWARDED_ALLOW_IPS", "*")
# Runtime management socket (`gunicornc`); kept in /tmp since the app user has no home dir.
control_socket = "/tmp/gunicorn.ctl"
accesslog = None
logconfig_dict = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"json": {"()": "app.core.logging.JsonFormatter"}},
    "handlers": {
        "stdout": {
            "class": "logging.StreamHandler",
            "formatter": "json",
            "stream": "ext://sys.stdout",
        }
    },
    "root": {"handlers": ["stdout"], "level": "INFO"},
    "loggers": {
        "gunicorn.error": {"handlers": ["stdout"], "level": "INFO", "propagate": False},
        "gunicorn.access": {"handlers": [], "level": "WARNING", "propagate": False},
    },
}


def child_exit(server: object, worker: object) -> None:
    # Drop the dead worker's live gauges so in-progress/pool gauges don't drift.
    multiprocess.mark_process_dead(worker.pid)  # type: ignore[attr-defined]
