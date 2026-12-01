import os
from typing import Any, ClassVar

from uvicorn_worker import UvicornWorker


class AppUvicornWorker(UvicornWorker):
    """Uvicorn worker with load shedding.

    Once a worker has `LIMIT_CONCURRENCY` connections/requests in flight it answers new ones
    with 503 immediately, instead of queueing them until clients time out. That keeps latency
    bounded under overload and gives the load balancer and clients a clear signal to back off.

    Idle keep-alive connections count towards the limit, so the gateway's pool of cached
    upstream connections must stay well below `LIMIT_CONCURRENCY` x workers x replicas. These
    503s are produced by Uvicorn before the app runs: they appear in the gateway logs but not in
    the app's metrics.
    """

    CONFIG_KWARGS: ClassVar[dict[str, Any]] = {
        "loop": "uvloop",
        "http": "httptools",
        "lifespan": "on",
        "proxy_headers": True,
        "limit_concurrency": int(os.getenv("LIMIT_CONCURRENCY", "256")),
        "timeout_graceful_shutdown": int(os.getenv("GRACEFUL_TIMEOUT", "25")),
    }
