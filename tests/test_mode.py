"""Trust-mode settings, and the mode recorded on each incident."""

import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from agent.config import Settings
from agent.manager import IncidentManager
from agent.server import create_app
from agent.signals import Signal
from agent.store import Store


def test_defaults_are_safe(monkeypatch):
    for k in ("DEVON_MODE", "TRUST_MIN_CONFIDENCE", "TRUST_MAX_AUTO_PER_HOUR"):
        monkeypatch.delenv(k, raising=False)
    s = Settings(_env_file=None)
    assert (s.devon_mode, s.trust_min_confidence, s.trust_max_auto_per_hour) == ("notrust", 0.85, 3)


@pytest.mark.parametrize("bad", [{"devon_mode": "yolo"}, {"trust_min_confidence": 1.5}, {"trust_max_auto_per_hour": -1}])
def test_invalid_settings_are_rejected(bad):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **bad)


async def test_incident_keeps_the_mode_it_was_opened_in(monkeypatch):
    class Notifier:
        async def update(self, inc, text): pass

    async def no_run(self, iid): pass
    monkeypatch.setattr(IncidentManager, "_run", no_run)
    store = Store(":memory:")
    s = Settings(_env_file=None, devon_mode="trust")
    m = IncidentManager(s, store, None, None, None, None, None, Notifier(), None, None)
    await m.on_signal(Signal("watch", "demo", "api", "OOMKilled", "x", "critical", []))
    m.mode = "notrust"
    await m.on_signal(Signal("watch", "demo", "redis", "OOMKilled", "x", "critical", []))
    assert [store.get(i)["mode"] for i in (1, 2)] == ["trust", "notrust"]


def test_mode_is_in_the_api():
    store = Store(":memory:")
    store.create("demo/api", "demo", "api", "critical", "t", mode="trust")
    health = SimpleNamespace(last_run={}, last_watchdog=0)
    client = TestClient(create_app(None, store, health, Settings(_env_file=None), "web"))
    assert client.get("/api/incidents").json()["incidents"][0]["mode"] == "trust"
    assert client.get("/api/incidents/1").json()["mode"] == "trust"


def test_old_database_gets_the_mode_column(tmp_path):
    path = tmp_path / "old.db"
    Store(path).create("demo/api", "demo", "api", "critical", "t")
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE incidents DROP COLUMN mode")
    db.commit()
    db.close()
    assert Store(path).get(1)["mode"] == "notrust"


async def test_kill_switch_changes_the_live_mode_and_tells_the_team():
    said = []

    class Notifier:
        async def update(self, inc, text): pass
        async def announce(self, text): said.append(text)

    m = IncidentManager(Settings(_env_file=None, devon_mode="notrust"), Store(":memory:"), None, None, None, None, None,
                        Notifier(), None, None)
    assert await m.set_mode("trust", "alice") == "Trust mode on" and m.mode == "trust"
    assert "Trust mode ON" in said[-1] and "alice" in said[-1]
    assert (await m.set_mode("trust", "bob")).startswith("already") and len(said) == 1
    assert "unknown mode" in await m.set_mode("yolo", "bob") and m.mode == "trust"
    await m.set_mode("notrust", "carol")
    assert m.mode == "notrust" and "NoTrust" in said[-1]


def test_mode_can_be_switched_over_the_api():
    class Manager:
        mode = "notrust"
        async def set_mode(self, mode, who):
            self.mode = mode
            return f"{mode} by {who}"

    s = SimpleNamespace(watch_namespaces=["demo"], llm_base_url="x", model_fast="f", model_smart="s", verify_window_s=60)
    health = SimpleNamespace(last_run={}, last_watchdog=None, beat=lambda name: None)
    c = TestClient(create_app(Manager(), Store(":memory:"), health, s, "web"))
    assert c.post("/api/mode", json={"mode": "trust", "who": "dana"}).json() == {"mode": "trust", "message": "trust by dana"}
    assert c.get("/api/mode").json() == {"mode": "trust"}
    assert c.post("/api/mode", json={"mode": "yolo"}).status_code == 400
