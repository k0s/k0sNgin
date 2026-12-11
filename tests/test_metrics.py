"""Tests for k0sNgin's Prometheus metrics (metrics.py and its wiring in main.py).

Most tests build a small app with its own ``CollectorRegistry``, so counts are
exact and independent of the shared app and of each other.
"""

import urllib.request

import pytest
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry

from k0sngin.metrics import (MetricsMiddleware, PathCounts, RequestMetrics,
                             normalize, parse_top_paths, prefixes, start_listener)


# --- Paths --------------------------------------------------------------------

@pytest.mark.parametrize("raw, normal", [
    ("/", "/"),
    ("/a/b.txt", "/a/b.txt"),
    ("/a/b/", "/a/b/"),
    ("/a//b///c.txt", "/a/b/c.txt"),
    ("/a/./b/", "/a/b/"),
    ("/a/anything/../b/", "/a/b/"),
    ("/a/..", "/"),
    ("/../../a.txt", "/a.txt"),
])
def test_normalize_gives_the_canonical_path(raw, normal):
    assert normalize(raw) == normal


def test_prefixes_of_a_file_are_its_directories_from_the_root_down():
    assert prefixes("/foo/bar/fleem.txt") == ["/*", "/foo/*", "/foo/bar/*"]


def test_a_directory_page_is_under_its_own_prefix():
    assert prefixes("/foo/bar/") == ["/*", "/foo/*", "/foo/bar/*"]


def test_the_home_page_is_under_root_only():
    assert prefixes("/") == ["/*"]


@pytest.mark.parametrize("bad", ["-1", "many", ""])
def test_parse_top_paths_rejects_anything_but_a_count(bad):
    with pytest.raises(ValueError):
        parse_top_paths(bad)


# --- Counting by path ---------------------------------------------------------

def _by_path(registry, path):
    return registry.get_sample_value("k0sngin_http_requests_by_path_total", {"path": path})


def _registry_with(counts):
    registry = CollectorRegistry()
    registry.register(counts)
    return registry


def test_a_path_counts_toward_every_prefix_and_itself():
    counts = PathCounts(top=10)
    registry = _registry_with(counts)
    counts.record("/foo/bar/fleem.txt")
    counts.record("/foo/other.txt")
    for path, expected in [("/*", 2), ("/foo/*", 2), ("/foo/bar/*", 1),
                           ("/foo/bar/fleem.txt", 1), ("/foo/other.txt", 1)]:
        assert _by_path(registry, path) == expected, path


def test_variants_count_as_the_canonical_path():
    counts = PathCounts(top=10)
    registry = _registry_with(counts)
    counts.record("/foo//bar.txt")
    counts.record("/foo/x/../bar.txt")
    assert _by_path(registry, "/foo/bar.txt") == 2
    assert _by_path(registry, "/foo/x/*") is None


def test_every_prefix_is_reported_but_only_the_top_exact_paths():
    counts = PathCounts(top=2)
    registry = _registry_with(counts)
    for path, n in [("/a/1.txt", 3), ("/a/2.txt", 2), ("/b/3.txt", 1)]:
        for _ in range(n):
            counts.record(path)
    assert _by_path(registry, "/a/1.txt") == 3
    assert _by_path(registry, "/a/2.txt") == 2
    assert _by_path(registry, "/b/3.txt") is None
    assert _by_path(registry, "/b/*") == 1


def test_a_path_back_in_the_top_reports_its_whole_count():
    counts = PathCounts(top=1)
    registry = _registry_with(counts)
    counts.record("/a.txt")
    counts.record("/b.txt")
    counts.record("/b.txt")
    assert _by_path(registry, "/a.txt") is None
    for _ in range(2):
        counts.record("/a.txt")
    assert _by_path(registry, "/a.txt") == 3


def test_equal_counts_keep_a_stable_order():
    counts = PathCounts(top=1)
    registry = _registry_with(counts)
    counts.record("/a.txt")
    counts.record("/b.txt")
    first = [p for p in ("/a.txt", "/b.txt") if _by_path(registry, p)]
    second = [p for p in ("/a.txt", "/b.txt") if _by_path(registry, p)]
    assert len(first) == 1 and first == second


def test_tracking_stops_at_the_backstop_but_known_paths_keep_counting():
    counts = PathCounts(top=10, max_tracked=2)
    registry = _registry_with(counts)
    counts.record("/a.txt")
    counts.record("/b.txt")
    counts.record("/c.txt")
    counts.record("/a.txt")
    assert _by_path(registry, "/a.txt") == 2
    assert _by_path(registry, "/c.txt") is None
    assert _by_path(registry, "/*") == 4


# --- Request metrics ----------------------------------------------------------

def _app(*, rate_limit=None, top_paths=50):
    """An app with a few routes behind MetricsMiddleware; returns (client, registry)."""
    registry = CollectorRegistry()
    metrics = RequestMetrics("abc1234", top_paths=top_paths, registry=registry)
    app = FastAPI()

    @app.get("/boom/now")
    async def boom():
        raise RuntimeError("boom")

    @app.get("/missing/{path:path}")
    async def missing(path: str):
        return PlainTextResponse("no", status_code=404)

    @app.get("/{path:path}")
    async def anything(path: str):
        return {"path": path}

    if rate_limit is not None:
        from k0sngin.main import RateLimitMiddleware
        app.add_middleware(RateLimitMiddleware, requests_per_minute=rate_limit)
    app.add_middleware(MetricsMiddleware, metrics=metrics)
    return TestClient(app, raise_server_exceptions=False), registry


def _count(registry, method="GET", code="200"):
    return registry.get_sample_value(
        "k0sngin_http_requests_total", {"method": method, "code": code})


def test_requests_are_counted_by_method_and_code_without_a_path():
    client, registry = _app()
    client.get("/docs/a.txt")
    client.get("/docs/b.txt")
    assert _count(registry) == 2


def test_failed_requests_get_no_path_series():
    client, registry = _app()
    client.get("/missing/wp-admin/x.php")
    assert _count(registry, code="404") == 1
    names = {s.labels.get("path") for m in registry.collect()
             if m.name == "k0sngin_http_requests_by_path" for s in m.samples}
    assert names == set()


def test_successful_requests_are_counted_by_path_without_the_query_string():
    client, registry = _app()
    client.get("/docs/a.txt?q=x")
    assert _by_path(registry, "/docs/a.txt") == 1
    assert _by_path(registry, "/docs/*") == 1


def test_duration_histogram_starts_at_zero_and_counts_every_request():
    client, registry = _app()
    duration = "k0sngin_http_request_duration_seconds_count"
    assert registry.get_sample_value(duration) == 0
    client.get("/docs/a.txt")
    client.get("/missing/x")
    assert registry.get_sample_value(duration) == 2


def test_other_methods_are_grouped():
    client, registry = _app()
    client.post("/x")
    assert _count(registry, method="other", code="405") == 1


def test_unhandled_errors_count_as_500():
    client, registry = _app()
    assert client.get("/boom/now").status_code == 500
    assert _count(registry, code="500") == 1


def test_rate_limited_requests_are_counted_when_metrics_is_outermost():
    client, registry = _app(rate_limit=1)
    client.get("/a")
    assert client.get("/b").status_code == 429
    assert _count(registry, code="429") == 1


def test_build_info_carries_the_commit():
    _client, registry = _app()
    assert registry.get_sample_value("k0sngin_build_info", {"commit": "abc1234"}) == 1


def test_render_cache_lookups_by_renderer_and_result():
    registry = CollectorRegistry()
    metrics = RequestMetrics("abc1234", registry=registry)
    metrics.render_cache_lookup("markdown", hit=False)
    metrics.render_cache_lookup("markdown", hit=True)
    metrics.render_cache_lookup("markdown", hit=True)
    sample = registry.get_sample_value
    assert sample("k0sngin_render_cache_lookups_total",
                  {"renderer": "markdown", "result": "hit"}) == 2
    assert sample("k0sngin_render_cache_lookups_total",
                  {"renderer": "markdown", "result": "miss"}) == 1


# --- Wiring and listener ------------------------------------------------------

def test_the_served_app_counts_requests_by_path(client):
    from k0sngin import main

    def served(path):
        return main.metrics.registry.get_sample_value(
            "k0sngin_http_requests_by_path_total", {"path": path}) or 0

    before = served("/hello.txt")
    assert client.get("/hello.txt").status_code == 200
    assert served("/hello.txt") == before + 1


def test_listener_serves_metrics_on_loopback_only():
    registry = CollectorRegistry()
    metrics = RequestMetrics("abc1234", registry=registry)
    metrics.observe("/a/b.txt", "GET", 200, 0.002)
    server = start_listener(0, registry=registry)
    try:
        address, port = server.server_address[:2]
        assert address == "127.0.0.1"
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read()
        assert b'k0sngin_build_info{commit="abc1234"} 1.0' in body
        assert b'k0sngin_http_requests_by_path_total{path="/a/*"} 1.0' in body
    finally:
        server.shutdown()
        server.server_close()


def test_no_created_series():
    client, registry = _app()
    client.get("/a.txt")
    names = {s.name for m in registry.collect() for s in m.samples}
    assert not any(name.endswith("_created") for name in names)
