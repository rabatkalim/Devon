"""Devon's own metrics (/metrics) and liveness (/healthz): what Prometheus watches Devon with."""

import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

from agent import metrics
from agent.config import Settings
from agent.server import create_app
from agent.store import Store


class Mgr:
    mode = "notrust"


def app(last_run=None, store=None):
    s = Settings(_env_file=None)
    health = SimpleNamespace(last_run=last_run or {}, last_watchdog=None, beat=lambda name: None)
    store = store or Store(":memory:")
    return TestClient(create_app(Mgr(), store, health, s, "web")), store


def sample(text: str, name: str) -> float:
    return float(next(ln.split()[-1] for ln in text.splitlines() if ln.startswith(name + " ") or ln.startswith(name + "{")))


def test_metrics_count_incidents_tokens_and_time_to_resolve():
    now = time.time()
    c, store = app({"watch": now - 5, "watch:pods/demo": now - 5, "sweep": now - 200})
    a = store.create("k1", "demo", "api", "critical", "OOM")
    store.update(a, state="RESOLVED", tokens=9000, llm_calls=2, created=now - 150, resolved=now)
    b = store.create("k2", "demo", "redis", "critical", "bad image")
    store.update(b, state="AWAITING_APPROVAL", tokens=1000, llm_calls=1)
    text = c.get("/metrics").text
    assert sample(text, "devon_incidents_total") == 2
    assert sample(text, "devon_incidents_open") == 1
    assert 'devon_incidents{state="RESOLVED"} 1' in text
    assert sample(text, "devon_llm_tokens_total") == 10000
    assert 'devon_time_to_resolve_seconds_bucket{le="120"} 0' in text
    assert 'devon_time_to_resolve_seconds_bucket{le="180"} 1' in text
    assert sample(text, "devon_detectors_stale") == 0      # sweep's limit is 400s, not 120s
    assert 'devon_detector_age_seconds{detector="watch"}' in text


def test_liveness_fails_only_when_a_detector_goes_silent():
    now = time.time()
    assert app({"watch": now - 5})[0].get("/healthz").status_code == 200
    assert app({})[0].get("/healthz").status_code == 200   # still starting: the scrape covers "never came up"
    r = app({"watch": now - 300, "logs": now - 5})[0].get("/healthz")
    assert r.status_code == 503 and r.json()["stale_detectors"] == ["watch"]
    assert metrics.stale_detectors({"watch": now - 300}, now) == ["watch"]
