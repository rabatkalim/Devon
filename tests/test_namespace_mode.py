"""One Devon per namespace (A2-3): in-cluster identities, namespace-scoped watches and tools,
configurable probes, and the Devon's name on everything it says."""

from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient
from kubernetes import config as kconfig

from agent.config import Settings
from agent.ingest.detectors import ProbeTarget, Watcher
from agent.kube import Kube, ensure_kubeconfig
from agent.main import probe_targets
from agent.notify.base import approval_card
from agent.server import create_app
from agent.store import Store
from agent.tools import readonly


def settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


# --- settings ---------------------------------------------------------------

def test_name_defaults_to_first_namespace_and_can_be_set():
    assert settings(watch_namespaces="shop").name == "devon/shop"
    assert settings(watch_namespaces="shop", devon_name="devon/team-a").name == "devon/team-a"


def test_watch_namespaces_must_not_be_empty():
    with pytest.raises(ValueError):
        settings(watch_namespaces=" , ")


def test_probes_come_from_config_and_only_watched_namespaces_run():
    s = settings(watch_namespaces="shop", probes="shop/web:80/=web, demo/api:80/healthz=api, garbage")
    targets = probe_targets(s)
    assert [(t.namespace, t.service, t.path, t.workload) for t in targets] == [("shop", "web:80", "/", "web")]


def test_default_probes_still_cover_the_demo_app():
    assert {t.workload for t in probe_targets(settings())} == {"frontend", "api"}


@pytest.mark.parametrize("spec", ["", "demo/api:80/healthz", "api:80/healthz=api", "/api:80=api", "demo/=api"])
def test_malformed_probe_is_rejected(spec):
    with pytest.raises(ValueError):
        ProbeTarget.parse(spec)


# --- in-cluster identities ----------------------------------------------------

def test_kubeconfig_is_generated_from_a_mounted_token_inside_the_cluster(tmp_path, monkeypatch):
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.96.0.1")
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "443")
    tok = tmp_path / "gate"
    tok.mkdir()
    (tok / "token").write_text("secret-token")
    (tok / "ca.crt").write_text("not a real ca")
    out = ensure_kubeconfig(tmp_path / "work/devon-gate.kubeconfig", tok, "shop")

    doc = yaml.safe_load(out.read_text())
    assert doc["clusters"][0]["cluster"]["server"] == "https://10.96.0.1:443"
    # The token file is referenced, not copied, so a rotated token is picked up.
    assert doc["users"][0]["user"] == {"tokenFile": str(tok / "token")}
    assert doc["contexts"][0]["context"]["namespace"] == "shop"
    assert oct(out.stat().st_mode & 0o777) == "0o600"
    # The Kubernetes client reads it and sends the token.
    api = kconfig.new_client_from_config(config_file=str(out))
    assert api.configuration.api_key["BearerToken"] == "Bearer secret-token"
    assert api.configuration.host == "https://10.96.0.1:443"


def test_existing_kubeconfig_wins_and_laptops_are_untouched(tmp_path, monkeypatch):
    existing = tmp_path / "read.kubeconfig"
    existing.write_text("keep me")
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.96.0.1")
    assert ensure_kubeconfig(existing, tmp_path, "demo").read_text() == "keep me"

    monkeypatch.delenv("KUBERNETES_SERVICE_HOST")
    missing = tmp_path / "nope.kubeconfig"
    assert ensure_kubeconfig(missing, tmp_path, "demo") == missing and not missing.exists()


def test_missing_token_leaves_the_path_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.96.0.1")
    p = tmp_path / "actor.kubeconfig"
    assert ensure_kubeconfig(p, tmp_path / "no-such-dir", "demo") == p and not p.exists()


# --- namespace-scoped watches ---------------------------------------------------

def fake_kube(scoped: bool) -> Kube:
    k = object.__new__(Kube)
    k.namespace_scoped = scoped
    fn = lambda *a, **kw: None  # noqa: E731
    k.core = SimpleNamespace(list_namespaced_pod=fn, list_namespaced_event=fn, list_namespaced_persistent_volume_claim=fn,
                             list_node=lambda: (_ for _ in ()).throw(AssertionError("listed nodes")))
    k.apps = SimpleNamespace(list_namespaced_deployment=fn)
    k.discovery = SimpleNamespace(list_namespaced_endpoint_slice=fn)
    k.custom = SimpleNamespace(list_namespaced_custom_object=fn)
    return k


def test_scoped_devon_does_not_watch_nodes_and_watches_only_its_argocd_app():
    w = Watcher(fake_kube(True), ["shop"], "argocd", lambda s: None, None, None, argocd_app="shop")
    names = {s[0]: s for s in w.streams()}
    assert "nodes" not in names
    assert names["argocd"][4] == {"field_selector": "metadata.name=shop"}
    assert all(n.endswith("/shop") for n in names if n != "argocd")


def test_cluster_wide_devon_still_watches_nodes():
    w = Watcher(fake_kube(False), ["demo"], "argocd", lambda s: None, None, None, argocd_app="demo")
    names = {s[0]: s for s in w.streams()}
    assert "nodes" in names and names["argocd"][4] == {}


def test_scoped_kube_never_lists_nodes():
    assert fake_kube(True).nodes() == []


# --- model tools ------------------------------------------------------------------

@pytest.fixture
def tools(monkeypatch):
    calls = []

    async def fake_kubectl(kubeconfig, *args, **kw):
        calls.append(args)
        return 0, "ok"
    monkeypatch.setattr(readonly, "kubectl", fake_kubectl)

    def build(allowed):
        return readonly.build_tools("kc", None, "http://prom", "apps", "argocd", "shop", "shop", allowed_namespaces=allowed), calls
    return build


async def test_scoped_tools_refuse_other_namespaces_and_cluster_objects(tools):
    reg, calls = tools(["shop"])
    assert "only read namespace" in (await reg.call("k8s_get", {"kind": "pod", "namespace": "demo"}))[0]
    assert "only read namespace" in (await reg.call("k8s_logs", {"pod": "x", "namespace": "demo"}))[0]
    assert "only read namespace" in (await reg.call("k8s_events", {"namespace": "kube-system"}))[0]
    assert "cluster-scoped" in (await reg.call("k8s_get", {"kind": "node"}))[0]
    assert "application 'shop'" in (await reg.call("k8s_get", {"kind": "application", "name": "demo"}))[0]
    assert calls == []
    assert (await reg.call("k8s_get", {"kind": "pod", "namespace": "shop"}))[0] == "ok"
    await reg.call("k8s_get", {"kind": "application", "name": "shop", "namespace": "shop"})
    assert calls[-1][-2:] == ("-n", "argocd")  # applications are read where ArgoCD keeps them


async def test_unscoped_tools_keep_cluster_reads(tools):
    reg, calls = tools(None)
    assert (await reg.call("k8s_get", {"kind": "node"}))[0] == "ok"
    assert (await reg.call("k8s_get", {"kind": "pod", "namespace": "demo"}))[0] == "ok"


# --- alerts, health, messages ----------------------------------------------------

class Recorder:
    def __init__(self): self.sigs = []
    async def on_signal(self, s): self.sigs.append(s)


def app(scoped: bool):
    s = settings(watch_namespaces="shop", namespace_scoped=scoped)
    health = SimpleNamespace(last_run={}, last_watchdog=None, beat=lambda name: None)
    rec = Recorder()
    return TestClient(create_app(rec, Store(":memory:"), health, s, "web")), rec


NODE_ALERT = {"alerts": [{"status": "firing", "labels": {"alertname": "KubeNodeNotReady", "node": "n1", "severity": "critical"},
                          "annotations": {"summary": "node down"}, "startsAt": "2026-01-01T00:00:00Z"}]}


def test_scoped_devon_leaves_node_alerts_to_others():
    c, rec = app(scoped=True)
    c.post("/alerts", json=NODE_ALERT)
    assert rec.sigs == []
    c, rec = app(scoped=False)
    c.post("/alerts", json=NODE_ALERT)
    assert [s.workload for s in rec.sigs] == ["node/n1"]


def test_health_names_the_devon_and_its_namespaces():
    h = app(scoped=True)[0].get("/api/health").json()
    assert h["name"] == "devon/shop" and h["namespaces"] == ["shop"] and h["namespace_scoped"] is True


def test_approval_card_says_which_devon_asks():
    card = approval_card({"id": 3, "workload": "web"}, name="devon/shop")
    assert card.startswith("🙋 [devon/shop] <b>Incident #3: web</b>")
