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
        status_code = 200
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
            if url.endswith("/api/overview"):
                return FakeResp({"total": 4, "fixed": 3, "handed": 0, "median_fix_s": 240})
            return FakeResp({"incidents": [{"id": 1, "workload": "cart", "state": "VERIFYING"},
                                           {"id": 2, "workload": "cart", "state": "RESOLVED"}],
                             "stats": {"open": 1, "resolved": 1}})
    monkeypatch.setattr(server_mod.httpx, "AsyncClient", FakeClient)

    devons = fleet_client(monkeypatch, ["http://shop:8088/", "http://dead:8088"]).get("/api/fleet").json()["devons"]
    me, shop, dead = devons
    assert me["name"] == "devon/demo" and me["url"] == "http://me" and me["open"][0]["workload"] == "api"
    assert shop["name"] == "devon/shop" and shop["url"] == "http://shop:8088"
    assert [i["id"] for i in shop["open"]] == [1]  # finished incidents are not "open"
    assert me["path"] == "/board" and me["news"]["workload"] == "api" and me["day"]["total"] == 1 and me["waiting"] == 0
    assert shop["path"] == "/d/shop/" and shop["news"]["id"] == 1 and shop["day"] == {"total": 4, "fixed": 3, "handed": 0, "median_fix_s": 240}
    assert dead["path"] == "/d/dead/"  # its address doesn't depend on it being up
    assert dead["ok"] is False and "refused" in dead["error"]


def test_fleet_page_is_served(monkeypatch):
    r = fleet_client(monkeypatch, []).get("/fleet")
    assert r.status_code == 200 and "All Devons" in r.text


def test_every_page_starts_with_the_logo_and_the_logo_is_served(monkeypatch):
    c = fleet_client(monkeypatch, ["http://shop:8088"])
    for page in ("/", "/board", "/d/shop/"):
        body = c.get(page).text.split("<body>")[1]
        # Absolute addresses: the same board is served at /board and /d/<key>/. The logo comes before anything else.
        assert '<img src="/devon-logo.png" alt="Devon"' in body
        assert body.index("/devon-logo.png") < min(body.index(x) for x in ("All Devons", "Choose a Devon", "<h1", "<nav") if x in body), page
    r = c.get("/devon-logo.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content.startswith(b"\x89PNG")


def test_front_page_lets_you_choose_only_when_there_is_a_choice(monkeypatch):
    many, one = fleet_client(monkeypatch, ["http://shop:8088"]), fleet_client(monkeypatch, [])
    assert "Choose a Devon" in many.get("/").text and "Choose a Devon" not in one.get("/").text
    board = one.get("/").text
    assert many.get("/board").text == many.get("/d/shop/").text == board
    assert many.get("/d/nobody/", follow_redirects=False).headers["location"] == "/"


def test_peer_keys_are_short_and_never_collide():
    keys = server_mod.peer_keys(["http://devon-shop.devon-system:8088/", "http://localhost:8089", "http://localhost:8090", "http://10.0.0.5:8088"])
    assert list(keys) == ["devon-shop", "localhost-8089", "localhost-8090", "10-0-0-5-8088"]
    assert keys["devon-shop"] == "http://devon-shop.devon-system:8088"


def peer_calls(monkeypatch, status=200, fail=False):
    calls = []
    real = server_mod.httpx.AsyncClient

    def handler(req):
        if fail:
            raise server_mod.httpx.ConnectError("refused")
        calls.append(req)
        return server_mod.httpx.Response(status, json={"message": "from shop"})
    monkeypatch.setattr(server_mod.httpx, "AsyncClient", lambda **k: real(transport=server_mod.httpx.MockTransport(handler), **k))
    return calls


def test_another_devons_board_works_through_this_one(monkeypatch):
    calls = peer_calls(monkeypatch)
    c = fleet_client(monkeypatch, ["http://shop:8088"])
    assert c.get("/d/shop/api/overview?hours=24").json() == {"message": "from shop"}
    c.post("/d/shop/api/incidents/3/approve", json={"who": "web"}, headers={"X-Devon-Token": "t", "Cookie": "a=b"})
    assert str(calls[0].url) == "http://shop:8088/api/overview?hours=24"
    assert str(calls[1].url) == "http://shop:8088/api/incidents/3/approve" and calls[1].content == b'{"who":"web"}'
    assert calls[1].headers["x-devon-token"] == "t" and "cookie" not in calls[1].headers


def test_the_other_devon_checks_the_token_not_this_one(monkeypatch):
    peer_calls(monkeypatch, status=401)
    assert fleet_client(monkeypatch, ["http://shop:8088"]).post("/d/shop/api/incidents/3/approve", json={}).status_code == 401


def test_only_the_boards_own_calls_pass_to_a_known_peer(monkeypatch):
    calls = peer_calls(monkeypatch)
    c = fleet_client(monkeypatch, ["http://shop:8088"])
    for path in ("shop/api/fleet", "nobody/api/health", "shop/api/%2e%2e/alerts", "shop/api/%2e%2e/metrics", "shop/api/incidents/3/approve"):
        assert c.get(f"/d/{path}").status_code == 404, path
    for path in ("shop/api/%2e%2e/alerts", "shop/api/incidents/3/delete", "shop/api/health"):
        assert c.post(f"/d/{path}", json={}).status_code == 404, path
    assert calls == []


def test_a_peer_that_is_down_gives_a_plain_error(monkeypatch):
    peer_calls(monkeypatch, fail=True)
    r = fleet_client(monkeypatch, ["http://shop:8088"]).get("/d/shop/api/incidents")
    assert r.status_code == 502 and r.json()["detail"] == "can't reach this Devon"
