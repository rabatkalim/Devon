"""Scoreboard API: the incident list carries enough of the diagnosis to show the root cause at a glance."""

from types import SimpleNamespace

from fastapi.testclient import TestClient

from agent.server import create_app
from agent.store import Store

DIAG = {"root_cause": "limit too low", "evidence": ["OOMKilled x3", "limit 96Mi", "usage 120Mi", "fourth line"],
        "suspect_commit": "abc1234", "suspect_change": "memory limit 512Mi -> 96Mi",
        "confidence": 0.92, "fix_class": "resources", "escalate_reason": None}


def client(store: Store) -> TestClient:
    settings = SimpleNamespace(watch_namespaces=["demo"], llm_base_url="x", model_fast="f", model_smart="s", verify_window_s=60)
    health = SimpleNamespace(last_run={}, last_watchdog=None, beat=lambda name: None)
    return TestClient(create_app(manager=None, store=store, health=health, settings=settings, notifier_name="web"))


def test_list_includes_diagnosis_summary_and_latest_step():
    store = Store(":memory:")
    iid = store.create("demo/api", "demo", "api", "critical", "api OOMKilled")
    store.update(iid, diagnosis=DIAG, fix={"title": "api: restore limit", "risk": "low"},
                 actions={"steps": [{"kind": "Pod", "name": "api-1", "reason": "wedged"}], "results": []})
    store.add_step(iid, "tool", "k8s_logs", "tail")
    store.add_step(iid, "diagnosis", "investigate+fix", "{}")

    inc = client(store).get("/api/incidents").json()["incidents"][0]

    assert inc["root_cause"] == "limit too low"
    assert inc["suspect_commit"] == "abc1234" and inc["suspect_change"].startswith("memory limit")
    assert inc["confidence"] == 0.92 and inc["fix_class"] == "resources" and inc["fix_risk"] == "low"
    assert inc["evidence"] == DIAG["evidence"][:3]
    assert inc["last_step"]["kind"] == "diagnosis"
    assert inc["mode"] == "notrust" and inc["actions"]["steps"][0]["name"] == "api-1"


def test_health_reports_mode():
    h = client(Store(":memory:")).get("/api/health").json()
    assert h["mode"] == "notrust" and h["actions_enabled"] is False


def test_list_handles_incident_without_diagnosis():
    store = Store(":memory:")
    store.create("demo/frontend", "demo", "frontend", "warning", "probe failing")

    inc = client(store).get("/api/incidents").json()["incidents"][0]

    assert inc["root_cause"] is None and inc["evidence"] == [] and inc["last_step"] is None


def test_board_is_served():
    r = client(Store(":memory:")).get("/")
    assert r.status_code == 200 and "Behind the scenes" in r.text
