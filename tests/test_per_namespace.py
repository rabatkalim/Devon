"""One Devon per namespace, outside the agent code: the Helm chart's permissions, the shop seed,
its chaos faults, and the fleet view. No cluster needed; helm/kubectl are only used offline."""

import shutil
import subprocess
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from agent import server as server_mod
from agent.config import ROOT, Settings
from agent.server import create_app
from agent.store import Store
from chaos.cli import FAULTS

CHART = ROOT / "deploy/devon"
SHOP = ROOT / "infra/gitops-seed/shop"


def render_chart(*sets: str) -> list[dict]:
    if not shutil.which("helm"):
        pytest.skip("helm not installed")
    args = ["helm", "template", "devon-shop", str(CHART), "-n", "devon-system"]
    for s in sets:
        args += ["--set", s]
    out = subprocess.run(args, capture_output=True, text=True, check=True).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def test_chart_grants_nothing_outside_the_watched_namespace():
    docs = render_chart("watchNamespace=shop", "argocd.app=shop", "actions.enabled=true")
    kinds = {d["kind"] for d in docs}
    assert not kinds & {"ClusterRole", "ClusterRoleBinding"}
    for d in docs:
        if d["kind"] in ("Role", "RoleBinding"):
            assert d["metadata"]["namespace"] in ("shop", "argocd"), d["metadata"]["name"]
        if d["kind"] == "Role":
            for rule in d["rules"]:
                assert "secrets" not in rule["resources"]
                assert "persistentvolumeclaims" not in rule["resources"] or "delete" not in rule["verbs"]
    argo = next(d for d in docs if d["kind"] == "Role" and d["metadata"]["namespace"] == "argocd")
    assert argo["rules"][0]["resourceNames"] == ["shop"]


def test_chart_runs_the_agent_namespace_scoped_with_its_own_name():
    docs = render_chart("watchNamespace=shop", "argocd.app=shop", "gitops.appsPath=shop")
    dep = next(d for d in docs if d["kind"] == "Deployment")
    env = {e["name"]: e.get("value") for e in dep["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["WATCH_NAMESPACES"] == "shop" and env["NAMESPACE_SCOPED"] == "true"
    assert env["DEVON_NAME"] == "devon/shop" and env["GITOPS_APPS_PATH"] == "shop" and env["ARGOCD_APP"] == "shop"
    assert dep["spec"]["replicas"] == 1
    # Without actions there is no devon-actor identity at all.
    assert not any(d["metadata"]["name"].endswith("-actor") for d in docs)


def test_shop_seed_renders_into_shop_without_colliding_with_demo():
    if not shutil.which("kubectl"):
        pytest.skip("kubectl not installed")
    out = subprocess.run(["kubectl", "kustomize", str(SHOP)], capture_output=True, text=True, check=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    assert {d["metadata"].get("namespace", d["metadata"]["name"]) for d in docs} == {"shop"}
    assert not any(d["kind"] == "Service" and d["spec"].get("type") == "NodePort" for d in docs)
    assert not any(d["kind"] == "PersistentVolumeClaim" for d in docs)
    cart = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "cart")
    assert cart["spec"]["replicas"] >= 2  # a wedged pod needs healthy siblings


@pytest.mark.parametrize("name", [n for n, f in FAULTS.items() if f.app == "shop"])
def test_shop_faults_apply_to_the_seed(name):
    f = FAULTS[name]
    for path, old, _ in f.edits:
        assert path.startswith("shop/")
        assert old in (SHOP / path.removeprefix("shop/")).read_text()


# --- fleet view -----------------------------------------------------------------

def fleet_client(monkeypatch, peers):
    s = Settings(_env_file=None, watch_namespaces="demo", fleet_peers=",".join(peers), public_url="http://me")
    store = Store(":memory:")
    store.create("demo/api", "demo", "api", "critical", "api OOMKilled")
    health = SimpleNamespace(last_run={}, last_watchdog=None, beat=lambda name: None)
    return TestClient(create_app(SimpleNamespace(mode="notrust"), store, health, s, "web"))


def test_fleet_shows_this_devon_and_peers_and_survives_a_dead_one(monkeypatch):
    class FakeResp:
        def __init__(self, data): self.data = data
        def raise_for_status(self): pass
        def json(self): return self.data

    class FakeClient:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def get(self, url, params=None):
            if url.startswith("http://dead"):
                raise ConnectionError("refused")
            if url.endswith("/api/health"):
                return FakeResp({"name": "devon/shop", "namespaces": ["shop"], "mode": "trust"})
            return FakeResp({"incidents": [{"id": 1, "workload": "cart", "state": "VERIFYING"},
                                           {"id": 2, "workload": "cart", "state": "RESOLVED"}],
                             "stats": {"open": 1, "resolved": 1}})
    monkeypatch.setattr(server_mod.httpx, "AsyncClient", FakeClient)

    devons = fleet_client(monkeypatch, ["http://shop:8088/", "http://dead:8088"]).get("/api/fleet").json()["devons"]
    me, shop, dead = devons
    assert me["name"] == "devon/demo" and me["url"] == "http://me" and me["open"][0]["workload"] == "api"
    assert shop["name"] == "devon/shop" and shop["url"] == "http://shop:8088"
    assert [i["id"] for i in shop["open"]] == [1]  # finished incidents are not "open"
    assert dead["ok"] is False and "refused" in dead["error"]


def test_fleet_page_is_served(monkeypatch):
    r = fleet_client(monkeypatch, []).get("/fleet")
    assert r.status_code == 200 and "Devon fleet" in r.text
