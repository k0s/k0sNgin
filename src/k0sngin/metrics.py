"""Prometheus metrics for k0sNgin: requests by configured path pattern.

Patterns (``K0SNGIN_METRICS_PATHS``, whitespace-separated, default ``/*``):

- ``/foo.txt`` matches exactly that path. ``/foo/`` is just the directory page.
- ``/foo/*`` matches ``/foo/`` and everything below it; ``/*`` matches every
  request. The star is only allowed at the end.

A request counts toward every pattern it matches. A path that matches no
pattern gets no series of its own, so probes for nonexistent paths cannot add
series. Matching is on the path only; the query string is ignored.

The metrics are served by their own listener, started only when
``K0SNGIN_METRICS_PORT`` is set, on ``K0SNGIN_METRICS_ADDRESS`` (default
``127.0.0.1``). Counters live in memory and start at zero on each start.
"""

import time
from dataclasses import dataclass

from prometheus_client import REGISTRY, CollectorRegistry, Counter, Histogram, Info
from prometheus_client import disable_created_metrics, start_http_server
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

# No `_created` timestamp series beside each counter and histogram: nothing
# here uses them, and they double the series count.
disable_created_metrics()

DEFAULT_PATTERNS = "/*"
DEFAULT_ADDRESS = "127.0.0.1"

# Most responses are file reads or render-cache hits: resolve the low end.
DURATION_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05,
                    0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

METHODS = frozenset({"GET", "HEAD"})


@dataclass(frozen=True)
class PathPattern:
    """One configured pattern: an exact path, or a prefix (written with ``*``)."""

    text: str

    @property
    def is_prefix(self) -> bool:
        return self.text.endswith("*")

    def matches(self, path: str) -> bool:
        if self.is_prefix:
            return path.startswith(self.text[:-1])
        return path == self.text


def parse_patterns(text: str) -> list[PathPattern]:
    """Parse whitespace-separated patterns; raise ValueError on a bad one."""
    patterns = []
    for item in text.split():
        if not item.startswith("/"):
            raise ValueError(f"metrics path pattern must start with '/': {item!r}")
        if "*" in item[:-1]:
            raise ValueError(f"'*' is only allowed at the end of a pattern: {item!r}")
        pattern = PathPattern(item)
        if pattern not in patterns:
            patterns.append(pattern)
    return patterns


class RequestMetrics:
    """The metrics k0sNgin reports, registered in one registry."""

    def __init__(self, patterns: list[PathPattern], commit: str,
                 registry: CollectorRegistry = REGISTRY):
        self.patterns = patterns
        self.registry = registry
        self.requests = Counter(
            "k0sngin_http_requests_total",
            "Requests, by configured path pattern, method and status code.",
            ("path", "method", "code"), registry=registry)
        self.duration = Histogram(
            "k0sngin_http_request_duration_seconds",
            "Time until the response starts, by configured path pattern.",
            ("path",), buckets=DURATION_BUCKETS, registry=registry)
        self.render_cache = Counter(
            "k0sngin_render_cache_lookups_total",
            "Render cache lookups, by renderer and result (hit or miss).",
            ("renderer", "result"), registry=registry)
        Info("k0sngin_build", "The commit being served.",
             registry=registry).info({"commit": commit})
        # Start every pattern's histogram at zero, so rates exist from the start.
        for pattern in patterns:
            self.duration.labels(pattern.text)

    def observe(self, path: str, method: str, code: int, seconds: float) -> None:
        method = method if method in METHODS else "other"
        for pattern in self.patterns:
            if pattern.matches(path):
                self.requests.labels(pattern.text, method, str(code)).inc()
                self.duration.labels(pattern.text).observe(seconds)

    def render_cache_lookup(self, renderer: str, hit: bool) -> None:
        self.render_cache.labels(renderer, "hit" if hit else "miss").inc()


class MetricsMiddleware(BaseHTTPMiddleware):
    """Time each request and record it. Add it last, so it is outermost and
    sees every response, including the rate limiter's 429s."""

    def __init__(self, app, metrics: RequestMetrics, clock=time.perf_counter):
        super().__init__(app)
        self.metrics = metrics
        self.clock = clock

    async def dispatch(self, request: Request, call_next):
        start = self.clock()
        code = 500
        try:
            response = await call_next(request)
            code = response.status_code
            return response
        finally:
            self.metrics.observe(request.url.path, request.method, code,
                                 self.clock() - start)


def start_listener(port: int, address: str = DEFAULT_ADDRESS,
                   registry: CollectorRegistry = REGISTRY):
    """Serve the registry on its own address and port, in a daemon thread.

    The address is always passed: the client's own default is 0.0.0.0.
    Returns the server, for shutdown.
    """
    server, _thread = start_http_server(port, addr=address, registry=registry)
    return server
