"""Tests for k0sNgin's Prometheus metrics (metrics.py and its wiring in main.py).

Most tests build a small app with its own ``CollectorRegistry``, so counts are
exact and independent of the shared app and of each other.
"""

import urllib.request

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry

from k0sngin.metrics import (MetricsMiddleware, PathPattern, RequestMetrics,
                             parse_patterns, start_listener)


# --- Patterns -----------------------------------------------------------------

def test_exact_pattern_matches_only_that_path():
    pattern = PathPattern("/foo.txt")
    assert pattern.matches("/foo.txt")
    assert not pattern.matches("/foo.txt.bak")
    assert not pattern.matches("/dir/foo.txt")


def test_directory_without_star_is_just_the_directory_page():
    pattern = PathPattern("/foo/")
    assert pattern.matches("/foo/")
    assert not pattern.matches("/foo/a.txt")


def test_star_matches_the_prefix_and_everything_below():
    pattern = PathPattern("/foo/*")
    assert pattern.matches("/foo/")
    assert pattern.matches("/foo/a.txt")
    assert pattern.matches("/foo/a/b/c")
    assert not pattern.matches("/foo")
    assert not pattern.matches("/foobar")


def test_root_star_matches_everything_and_root_alone_only_the_home_page():
    assert PathPattern("/*").matches("/anything/at/all")
    assert PathPattern("/").matches("/")
    assert not PathPattern("/").matches("/hello.txt")


def test_parse_patterns_splits_on_whitespace_and_drops_duplicates():
    patterns = parse_patterns(" /*\n/docs/*  /hello.txt /* ")
    assert [p.text for p in patterns] == ["/*", "/docs/*", "/hello.txt"]


@pytest.mark.parametrize("bad", ["/foo/*/bar", "/*.txt", "foo/*", "*"])
def test_parse_patterns_rejects_a_star_before_the_end_or_no_leading_slash(bad):
    with pytest.raises(ValueError):
        parse_patterns(bad)


# --- Request metrics ----------------------------------------------------------

def _app(patterns, *, rate_limit=None):
    """An app with a few routes behind MetricsMiddleware; returns (client, registry)."""
    registry = CollectorRegistry()
    metrics = RequestMetrics(parse_patterns(patterns), "abc1234", registry=registry)
    app = FastAPI()

    @app.get("/boom/now")
    async def boom():
        raise RuntimeError("boom")

    @app.get("/{path:path}")
    async def anything(path: str):
        return {"path": path}

    if rate_limit is not None:
        from k0sngin.main import RateLimitMiddleware
        app.add_middleware(RateLimitMiddleware, requests_per_minute=rate_limit)
    app.add_middleware(MetricsMiddleware, metrics=metrics)
    return TestClient(app, raise_server_exceptions=False), registry


def _count(registry, path, method="GET", code="200"):
    return registry.get_sample_value(
        "k0sngin_http_requests_total", {"path": path, "method": method, "code": code})


def test_a_request_counts_toward_every_pattern_it_matches():
    client, registry = _app("/* /docs/* /docs/a.txt")
    client.get("/docs/a.txt")
    client.get("/docs/b.txt")
    client.get("/other")
    assert _count(registry, "/*") == 3
    assert _count(registry, "/docs/*") == 2
    assert _count(registry, "/docs/a.txt") == 1


def test_query_string_is_ignored():
    client, registry = _app("/search")
    client.get("/search?q=x")
    assert _count(registry, "/search") == 1


def test_an_unmatched_path_gets_no_series():
    client, registry = _app("/docs/*")
    client.get("/wp-admin.php")
    names = {s.labels.get("path") for m in registry.collect()
             if m.name == "k0sngin_http_requests" for s in m.samples}
    assert names <= {"/docs/*"}


def test_duration_histogram_is_per_pattern_and_starts_at_zero():
    client, registry = _app("/* /docs/*")
    assert registry.get_sample_value(
        "k0sngin_http_request_duration_seconds_count", {"path": "/docs/*"}) == 0
    client.get("/docs/a.txt")
    assert registry.get_sample_value(
        "k0sngin_http_request_duration_seconds_count", {"path": "/docs/*"}) == 1


def test_other_methods_are_grouped():
    client, registry = _app("/*")
    client.post("/x")
    assert _count(registry, "/*", method="other", code="405") == 1


def test_unhandled_errors_count_as_500():
    client, registry = _app("/*")
    assert client.get("/boom/now").status_code == 500
    assert _count(registry, "/*", code="500") == 1


def test_rate_limited_requests_are_counted_when_metrics_is_outermost():
    client, registry = _app("/*", rate_limit=1)
    client.get("/a")
    assert client.get("/b").status_code == 429
    assert _count(registry, "/*", code="429") == 1


def test_build_info_carries_the_commit():
    _client, registry = _app("/*")
    assert registry.get_sample_value("k0sngin_build_info", {"commit": "abc1234"}) == 1


def test_render_cache_lookups_by_renderer_and_result():
    registry = CollectorRegistry()
    metrics = RequestMetrics([], "abc1234", registry=registry)
    metrics.render_cache_lookup("markdown", hit=False)
    metrics.render_cache_lookup("markdown", hit=True)
    metrics.render_cache_lookup("markdown", hit=True)
    sample = registry.get_sample_value
    assert sample("k0sngin_render_cache_lookups_total",
                  {"renderer": "markdown", "result": "hit"}) == 2
    assert sample("k0sngin_render_cache_lookups_total",
                  {"renderer": "markdown", "result": "miss"}) == 1


# --- Wiring and listener ------------------------------------------------------

def test_the_served_app_counts_requests_under_the_default_pattern(client):
    from k0sngin import main

    def served():
        return main.metrics.registry.get_sample_value(
            "k0sngin_http_requests_total", {"path": "/*", "method": "GET", "code": "200"}) or 0

    before = served()
    assert client.get("/hello.txt").status_code == 200
    assert served() == before + 1


def test_listener_serves_metrics_on_loopback_only():
    registry = CollectorRegistry()
    RequestMetrics(parse_patterns("/*"), "abc1234", registry=registry)
    server = start_listener(0, registry=registry)
    try:
        address, port = server.server_address[:2]
        assert address == "127.0.0.1"
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read()
        assert b'k0sngin_build_info{commit="abc1234"} 1.0' in body
    finally:
        server.shutdown()
        server.server_close()


def test_no_created_series():
    _client, registry = _app("/*")
    names = {s.name for m in registry.collect() for s in m.samples}
    assert not any(name.endswith("_created") for name in names)
