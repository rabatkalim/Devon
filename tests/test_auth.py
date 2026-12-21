"""API tokens: changing things needs API_TOKEN, Alertmanager needs WEBHOOK_TOKEN, reading stays open."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from agent.config import Settings
from agent.server import create_app
from agent.store import Store


class Mgr:
    mode = "notrust"

    def __init__(self): self.approved, self.signals = [], []
    async def approve(self, iid, who): self.approved.append(iid); return "approved"
    async def reject(self, iid, who, reason): return "rejected"
    async def explain(self, iid): return "text"
    async def on_signal(self, s): self.signals.append(s)


def client(**kw):
    s = Settings(_env_file=None, **kw)
    health = SimpleNamespace(last_run={}, last_watchdog=None, beat=lambda name: None)
    m = Mgr()
    return TestClient(create_app(m, Store(":memory:"), health, s, "web")), m


ALERT = {"alerts": [{"status": "firing", "labels": {"alertname": "DemoHighErrorRate", "namespace": "demo", "pod": "api-1",
                                                   "severity": "critical"}, "annotations": {"summary": "x"},
                     "startsAt": "2026-01-01T00:00:00Z"}]}


@pytest.mark.parametrize("path", ["/api/incidents/1/approve", "/api/incidents/1/reject", "/api/incidents/1/explain",
                                  "/api/incidents/clear", "/api/incidents/restore", "/api/incidents/1/clear"])
def test_write_endpoints_need_the_api_token(path):
    c, _ = client(api_token="s3cret")
    assert c.post(path, json={}).status_code == 401
    assert c.post(path, json={}, headers={"X-Devon-Token": "wrong"}).status_code == 401
    assert c.post(path, json={}, headers={"Authorization": "Bearer s3cret"}).status_code != 401


def test_approval_goes_through_with_the_token():
    c, m = client(api_token="s3cret")
    r = c.post("/api/incidents/4/approve", json={"who": "web"}, headers={"X-Devon-Token": "s3cret"})
    assert r.status_code == 200 and m.approved == [4]


def test_reading_the_board_needs_no_token():
    c, _ = client(api_token="s3cret", webhook_token="w")
    assert c.get("/api/incidents").status_code == 200
    h = c.get("/api/health").json()
    assert c.get("/").status_code == 200 and h["auth"] == {"api": True, "webhook": True}


def test_alerts_need_the_webhook_token_not_the_api_token():
    c, m = client(api_token="s3cret", webhook_token="w3bhook")
    assert c.post("/alerts", json=ALERT, headers={"Authorization": "Bearer s3cret"}).status_code == 401
    assert c.post("/alerts", json=ALERT, headers={"Authorization": "Bearer w3bhook"}).status_code == 200
    assert len(m.signals) == 1


def test_without_tokens_everything_stays_open():
    c, m = client()
    assert c.post("/api/incidents/2/approve", json={}).status_code == 200 and m.approved == [2]
    assert c.post("/alerts", json=ALERT).status_code == 200


def test_switching_trust_mode_needs_the_api_token():
    c, m = client(api_token="s3cret")
    m.set_mode = lambda mode, who: _set(m, mode)
    assert c.post("/api/mode", json={"mode": "trust"}).status_code == 401 and m.mode == "notrust"
    r = c.post("/api/mode", json={"mode": "trust"}, headers={"X-Devon-Token": "s3cret"})
    assert r.status_code == 200 and m.mode == "trust"
    assert c.get("/api/mode").status_code == 200  # reading the mode stays open


async def _set(m, mode):
    m.mode = mode
    return "ok"
