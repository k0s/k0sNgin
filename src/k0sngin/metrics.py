"""Prometheus metrics for k0sNgin.

Every request counts toward ``k0sngin_http_requests_total{method, code}`` and
``k0sngin_http_request_duration_seconds``.

Successful requests (status below 400) also count toward
``k0sngin_http_requests_by_path_total{path}``, once for each directory prefix of
their path and once for the path itself. ``/foo/bar/fleem.txt`` counts toward
``/*``, ``/foo/*``, ``/foo/bar/*`` and ``/foo/bar/fleem.txt``. Every prefix is
reported; of the exact paths, only the ``K0SNGIN_METRICS_TOP_PATHS`` most
requested since the start (default 50). Failed requests are left out, so probes
for paths that don't exist add no series: the series are bounded by the site.
Paths are normalized first (repeated slashes, ``.`` and ``..``), because the site
serves ``/a//b`` and ``/a/x/../b`` as ``/a/b``.

The metrics are served by their own listener, started only when
``K0SNGIN_METRICS_PORT`` is set, on ``K0SNGIN_METRICS_ADDRESS`` (default
``127.0.0.1``). Counters live in memory and start at zero on each start.
"""

import heapq
import posixpath
import re
import threading
import time

from prometheus_client import REGISTRY, CollectorRegistry, Counter, Histogram, Info
from prometheus_client import disable_created_metrics, start_http_server
from prometheus_client.core import CounterMetricFamily
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

# No `_created` timestamp series beside each counter and histogram: nothing
# here uses them, and they double the series count.
disable_created_metrics()

DEFAULT_ADDRESS = "127.0.0.1"
DEFAULT_TOP_PATHS = 50

# A backstop on memory: paths and prefixes past this many are not tracked.
# The site has a few thousand files, so it is not reached in normal use.
MAX_TRACKED = 10_000

# Most responses are file reads or render-cache hits: resolve the low end.
DURATION_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05,
                    0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

METHODS = frozenset({"GET", "HEAD"})

BY_PATH = "k0sngin_http_requests_by_path"
BY_PATH_HELP = ("Successful requests (status below 400), by directory prefix "
                "(ending in *) and by the most requested exact paths.")


def normalize(path: str) -> str:
    """Collapse repeated slashes and resolve ``.`` and ``..``; keep a trailing slash."""
    collapsed = re.sub("/+", "/", path)
    normal = posixpath.normpath(collapsed)
    if normal != "/" and collapsed.endswith("/"):
        normal += "/"
    return normal


def prefixes(path: str) -> list[str]:
    """The directory prefixes of a normalized path, from ``/*`` down."""
    directories = path.split("/")[1:-1]
    return ["/" + "".join(d + "/" for d in directories[:depth]) + "*"
            for depth in range(len(directories) + 1)]


def parse_top_paths(text: str) -> int:
    """Parse K0SNGIN_METRICS_TOP_PATHS; raise ValueError unless it is a count."""
    top = int(text)
    if top < 0:
        raise ValueError(f"K0SNGIN_METRICS_TOP_PATHS must not be negative: {text!r}")
    return top


class PathCounts:
    """Counts of successful requests by prefix and exact path, as a collector.

    Every exact path's count is kept, so a path that leaves the top N and comes
    back reports its true count, not a reset.
    """

    def __init__(self, top: int, max_tracked: int = MAX_TRACKED):
        self.top = top
        self.max_tracked = max_tracked
        self._prefixes: dict[str, int] = {}
        self._paths: dict[str, int] = {}
        # Requests are recorded in the event loop, scrapes read in the
        # listener's thread.
        self._lock = threading.Lock()

    def _bump(self, counts: dict[str, int], key: str) -> None:
        if key in counts:
            counts[key] += 1
        elif len(counts) < self.max_tracked:
            counts[key] = 1

    def record(self, path: str) -> None:
        path = normalize(path)
        with self._lock:
            for prefix in prefixes(path):
                self._bump(self._prefixes, prefix)
            self._bump(self._paths, path)

    def describe(self):
        yield CounterMetricFamily(BY_PATH, BY_PATH_HELP, labels=["path"])

    def collect(self):
        with self._lock:
            prefix_counts = sorted(self._prefixes.items())
            # Ties broken by path, so equal counts don't swap places between scrapes.
            top = heapq.nlargest(self.top, self._paths.items(),
                                 key=lambda item: (item[1], item[0]))
        family = CounterMetricFamily(BY_PATH, BY_PATH_HELP, labels=["path"])
        for path, count in prefix_counts + top:
            family.add_metric([path], count)
        yield family


class RequestMetrics:
    """The metrics k0sNgin reports, registered in one registry."""

    def __init__(self, commit: str, top_paths: int = DEFAULT_TOP_PATHS,
                 registry: CollectorRegistry = REGISTRY):
        self.registry = registry
        self.requests = Counter(
            "k0sngin_http_requests_total",
            "Requests, by method and status code.",
            ("method", "code"), registry=registry)
        self.duration = Histogram(
            "k0sngin_http_request_duration_seconds",
            "Time until the response starts.",
            buckets=DURATION_BUCKETS, registry=registry)
        self.render_cache = Counter(
            "k0sngin_render_cache_lookups_total",
            "Render cache lookups, by renderer and result (hit or miss).",
            ("renderer", "result"), registry=registry)
        Info("k0sngin_build", "The commit being served.",
             registry=registry).info({"commit": commit})
        self.by_path = PathCounts(top_paths)
        registry.register(self.by_path)

    def observe(self, path: str, method: str, code: int, seconds: float) -> None:
        method = method if method in METHODS else "other"
        self.requests.labels(method, str(code)).inc()
        self.duration.observe(seconds)
        if code < 400:
            self.by_path.record(path)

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
