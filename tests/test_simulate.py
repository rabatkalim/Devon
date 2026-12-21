"""Simulation (feature C: D1-3, D1-4, A2-1, A2-2): sandbox manifests, the reproduced/fixed decision,
the gate check, Trust, and the manager's feedback loop. No cluster: kubectl and the API are faked."""

import time
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from agent import simulate
from agent.config import Settings
from agent.gate.validate import Gate, GateResult
from agent.simulate import Judge, Simulator, problems, rewrite, sandbox_objects
from agent.trust import approval_reason
from tests.test_manager import DIAG, FakeLLM, make, wait_state, sig  # noqa: F401  (fixture)

RENDER = """
apiVersion: v1
kind: Namespace
metadata: {name: demo}
---
apiVersion: v1
kind: Service
metadata: {name: frontend, namespace: demo, annotations: {argocd.argoproj.io/tracking-id: x}}
spec: {type: NodePort, ports: [{port: 80, nodePort: 30000}]}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: api, namespace: demo}
spec: {replicas: 1}
---
apiVersion: monitoring.coreos.com/v1
kind: PodMonitor
metadata: {name: demo-apps, namespace: demo}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata: {name: something}
"""


def iso(ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- manifests --------------------------------------------------------------------

def test_rewrite_moves_everything_into_the_sandbox_and_drops_what_would_collide():
    docs, left_out = rewrite(RENDER, "devon-sim-7-11-ab12-main")
    assert {d["kind"] for d in docs} == {"Service", "Deployment"}
    assert all(d["metadata"]["namespace"] == "devon-sim-7-11-ab12-main" for d in docs)
    svc = next(d for d in docs if d["kind"] == "Service")
    assert svc["spec"]["type"] == "ClusterIP" and "nodePort" not in svc["spec"]["ports"][0]
    assert "annotations" not in svc["metadata"]  # ArgoCD must not think it owns sandbox objects
    assert left_out == ["PodMonitor/demo-apps (monitoring)", "ClusterRole/something"]


def test_sandbox_namespace_is_labelled_and_quota_bound():
    ns, quota = sandbox_objects("devon-sim-3-11-ab12-fix", 3)
    assert ns["metadata"]["labels"]["devon.dev/sim"] == "true"
    assert quota["kind"] == "ResourceQuota" and quota["metadata"]["namespace"] == "devon-sim-3-11-ab12-fix"


def test_guard_policy_confines_devon_sim():
    docs = list(yaml.safe_load_all(open("infra/rbac/sim.yaml")))
    pol = next(d for d in docs if d["kind"] == "ValidatingAdmissionPolicy")
    assert pol["spec"]["failurePolicy"] == "Fail"
    assert "devon-system:devon-sim" in pol["spec"]["matchConditions"][0]["expression"]
    assert "devon-sim-" in pol["spec"]["validations"][0]["expression"]
    binding = next(d for d in docs if d["kind"] == "ValidatingAdmissionPolicyBinding")
    assert binding["spec"]["validationActions"] == ["Deny"]
    role = next(d for d in docs if d["kind"] == "ClusterRole")
    assert not any("secrets" in r["resources"] for r in role["rules"])


# --- deciding ---------------------------------------------------------------------

def oom_pod(name="api-1"):
    return {"metadata": {"name": name, "namespace": "s", "labels": {"app": "api"}, "creationTimestamp": iso(30)},
            "status": {"phase": "Running", "containerStatuses": [{
                "name": "api", "restartCount": 2, "state": {"waiting": {"reason": "CrashLoopBackOff"}},
                "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137}}}]}}


def test_problems_use_the_detector_rules_for_the_workload_only():
    other = oom_pod("redis-1")
    other["metadata"]["labels"] = {"app": "redis"}
    found = problems([oom_pod(), other], [], [], [], "api", time.time())
    assert [s for s, _ in found] == ["OOMKilled"]


def test_startup_probe_failures_of_a_pod_that_is_now_ready_are_not_problems():
    now = time.time()
    ready = {"metadata": {"name": "api-7b5797cc4-zjvmj", "namespace": "s", "labels": {"app": "api"}, "creationTimestamp": iso(60)},
             "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True", "lastTransitionTime": iso(20)}],
                        "containerStatuses": [{"name": "api", "restartCount": 0, "state": {"running": {}}}]}}
    ev = {"type": "Warning", "reason": "Unhealthy", "message": "Readiness probe failed: connection refused",
          "lastTimestamp": iso(50), "involvedObject": {"kind": "Pod", "name": "api-7b5797cc4-zjvmj", "namespace": "s"}}
    assert problems([ready], [], [], [ev], "api", now) == []  # came up after the failure: start-up noise
    unready = {**ready, "status": {**ready["status"], "conditions": [{"type": "Ready", "status": "False",
                                                                       "lastTransitionTime": iso(55)}]}}
    assert [s for s, _ in problems([unready], [], [], [ev], "api", now)] == ["ProbeFailing"]


def test_hard_symptom_reproduces_at_once_soft_one_only_after_startup():
    j = Judge("api", {"OOMKilled"}, settle_s=30, start=0)
    j.observe_main([("Unavailable", "api: 0/1")], now=5)
    j.observe_main([("Unavailable", "api: 0/1")], now=10)
    assert not j.reproduced  # a fresh copy is unavailable while it starts
    j.observe_main([("OOMKilled", "api OOMKilled")], now=15)
    assert j.reproduced and "same as the incident" in j.summary()

    j = Judge("api", {"ProbeFailed"}, settle_s=30, start=0)
    j.observe_main([("ProbeFailed", "GET api/deps -> 503")], now=35)
    assert not j.reproduced
    j.observe_main([("ProbeFailed", "GET api/deps -> 503")], now=40)
    assert j.reproduced


def test_a_soft_symptom_both_copies_share_is_start_up_not_the_fault():
    j = Judge("api", {"OOMKilled"}, settle_s=30, start=0)
    for now in (35, 40, 45, 50):  # healthy app on both sides; redis still coming up in both
        j.observe_main([("ProbeFailed", "GET api/deps -> 503")], now, control={"ProbeFailed"})
    assert not j.reproduced and "not reproduced" in j.summary()
    j.observe_main([("ProbeFailed", "GET api/deps -> 503")], 55, control=set())  # only the broken copy now
    j.observe_main([("ProbeFailed", "GET api/deps -> 503")], 60, control=set())
    assert j.reproduced
    j = Judge("api", {"OOMKilled"}, settle_s=30, start=0)
    j.observe_main([("OOMKilled", "api OOMKilled")], 5, control={"OOMKilled"})  # hard symptoms always count
    assert j.reproduced


def test_fix_must_roll_out_and_stay_clean():
    j = Judge("api", set(), healthy_s=30, start=0)
    j.observe_fix([], rolled_out=False, now=5)
    assert not j.fixed(100)
    j.observe_fix([], rolled_out=True, now=10)
    j.observe_fix([("NotReady", "api not ready")], rolled_out=True, now=20)  # a relapse restarts the clock
    j.observe_fix([], rolled_out=True, now=25)
    assert not j.fixed(50) and j.fixed(55)


def test_orphaned_sandboxes_are_found_by_age_and_label():
    sim = Simulator("kc", [], max_age_s=600)
    nss = [
        {"metadata": {"name": "devon-sim-1-11-aa-main", "labels": {"devon.dev/sim": "true"}, "creationTimestamp": iso(900)}},
        {"metadata": {"name": "devon-sim-2-11-aa-main", "labels": {"devon.dev/sim": "true"}, "creationTimestamp": iso(60)}},
        {"metadata": {"name": "devon-sim-3-11-aa-main", "creationTimestamp": iso(900)}},   # not labelled: not ours
        {"metadata": {"name": "demo", "labels": {"devon.dev/sim": "true"}, "creationTimestamp": iso(900)}},
    ]
    assert sim.stale_namespaces(nss, time.time()) == ["devon-sim-1-11-aa-main"]


# --- a whole run against a fake cluster ---------------------------------------------

class FakeKube:
    """Pods per namespace suffix: -main shows the incident's OOM, -fix is healthy (or not)."""

    def __init__(self, fix_healthy=True, main_broken=True):
        self.fix_healthy, self.main_broken = fix_healthy, main_broken

    def pods(self, ns):
        bad = ns.endswith("-main") and self.main_broken or ns.endswith("-fix") and not self.fix_healthy
        return [oom_pod()] if bad else []

    def deployments(self, ns):
        return [{"metadata": {"name": "api", "generation": 1}, "spec": {"replicas": 1},
                 "status": {"observedGeneration": 1, "updatedReplicas": 1, "availableReplicas": 1}}]

    def endpointslices(self, ns): return []
    def events(self, ns): return []
    def service_get(self, ns, svc, path, timeout=5): return 200, "ok"


@pytest.fixture
def sim(monkeypatch):
    applied, deleted = [], []

    async def fake_kubectl(kubeconfig, *args, stdin=None, timeout=30):
        if args[:2] == ("create", "configmap"):
            return 1, 'denied: devon-sim may only write inside devon-sim-* namespaces'
        if args[0] == "apply":
            applied.append(list(yaml.safe_load_all(stdin)))
        if args[:2] == ("delete", "namespace"):
            deleted.append(args[2])
        return 0, "ok"
    monkeypatch.setattr(simulate, "kubectl", fake_kubectl)

    def build(kube):
        s = Simulator("kc", ["demo/api:80/deps=api"], window_s=20, healthy_s=5, poll_s=0.01)
        s._kube = kube
        return s, applied, deleted
    return build


async def test_run_reproduces_and_fixes_then_cleans_up(sim, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(simulate.time, "time", lambda: clock[0])

    async def tick(_):
        clock[0] += 3
    monkeypatch.setattr(simulate.asyncio, "sleep", tick)
    s, applied, deleted = sim(FakeKube())
    res = await s.run(7, 11, RENDER, RENDER, "api", {"OOMKilled"}, "resources")
    assert res.reproduced and res.fixed and res.ok
    assert "OOMKilled (same as the incident)" in res.detail and "healthy for" in res.detail
    namespaces = {d["metadata"]["name"] for d in applied[0] if d["kind"] == "Namespace"}
    assert len(namespaces) == 2 and all(n.startswith("devon-sim-7-11-") for n in namespaces)
    assert set(deleted) == namespaces


async def test_run_reports_a_fix_that_does_not_work(sim, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(simulate.time, "time", lambda: clock[0])

    async def tick(_):
        clock[0] += 3
    monkeypatch.setattr(simulate.asyncio, "sleep", tick)
    s, _, deleted = sim(FakeKube(fix_healthy=False))
    res = await s.run(7, 11, RENDER, RENDER, "api", {"OOMKilled"}, "resources")
    assert res.reproduced and res.fixed is False and not res.ok
    assert "still failing" in res.detail and len(deleted) == 2


async def test_no_sandbox_without_the_guard_policy(sim, monkeypatch):
    s, applied, _ = sim(FakeKube())

    async def permissive(kubeconfig, *args, stdin=None, timeout=30):
        return 0, "configmap/devon-sim-guard-check created (server dry run)"
    monkeypatch.setattr(simulate, "kubectl", permissive)
    res = await s.run(7, 11, RENDER, RENDER, "api", {"OOMKilled"}, "resources")
    assert res.skipped and res.reason == "unavailable" and "guard policy is not in force" in res.detail
    assert applied == []


async def test_pvc_faults_are_not_simulated(sim):
    s, applied, _ = sim(FakeKube())
    res = await s.run(7, 11, RENDER, RENDER, "redis", {"PersistentVolumeFillingUp"}, "pvc_size")
    assert res.skipped and res.reason == "not simulated" and applied == []


# --- gate and Trust -------------------------------------------------------------------

def gate_with(*checks) -> dict:
    r = GateResult(blast_radius=["rolling restart of Deployment/api (1 pod)"])
    r.add("allowlist", True, "ok")
    for c in checks:
        c = dict(c)
        r.add(c.pop("name"), c.pop("ok"), c.pop("detail", ""), **c)
    return r.to_dict()


@pytest.mark.parametrize("check, reason", [
    ({"name": "simulation", "ok": True, "skipped": True, "reason": "disabled"}, None),
    ({"name": "simulation", "ok": True, "reproduced": True, "fixed": True}, None),
    ({"name": "simulation", "ok": True, "skipped": True, "reason": "unavailable", "detail": "simulation unavailable: x"},
     "could not be simulated"),
    ({"name": "simulation", "ok": True, "skipped": True, "reason": "not simulated", "detail": "not simulated: pvc"},
     "could not be simulated"),
])
def test_trust_needs_a_proved_fix_when_simulation_is_on(check, reason):
    s = Settings(_env_file=None)
    fix = {"risk": "low", "confidence": 0.95, "assessment": {"level": "simple"}}
    why = approval_reason(s, "trust", {}, {"confidence": 0.95}, fix, gate_with(check), 0)
    assert (why is None) if reason is None else (reason in why)


async def test_gate_reports_simulation_as_skipped_when_off(tmp_path):
    g = Gate(tmp_path / "kc", "demo", tmp_path, tmp_path, "apps")
    r = GateResult()
    r.add("allowlist", True)
    await g._simulate(r, "old", "new", {"id": 1, "workload": "api"})
    assert r.checks[-1]["name"] == "simulation" and r.checks[-1]["skipped"] and r.passed


async def test_gate_runs_the_simulator_with_the_incident(tmp_path):
    seen = {}

    class FakeSim:
        async def run(self, iid, attempt, old, new, workload, symptoms, fix_class):
            seen.update(iid=iid, workload=workload, symptoms=symptoms, old=old)
            return simulate.SimResult(reproduced=True, fixed=False, detail="reproduced; still failing")
    g = Gate(tmp_path / "kc", "demo", tmp_path, tmp_path, "apps", simulator=FakeSim())
    r = GateResult()
    r.add("allowlist", True)
    await g._simulate(r, "old render", "new", {"id": 4, "attempt": 11, "workload": "api", "symptoms": ["OOMKilled"]})
    assert seen == {"iid": 4, "workload": "api", "symptoms": {"OOMKilled"}, "old": "old render"}
    assert not r.passed and r.checks[-1]["fixed"] is False


# --- feedback loop (A2-2) ------------------------------------------------------------

class SimGate:
    """Fails the simulation a given way on the first `fails` runs, then passes."""

    def __init__(self, reproduced, fails=1):
        self.reproduced, self.fails, self.calls = reproduced, fails, []

    async def run(self, repo_dir, old, new, incident=None):
        self.calls.append(incident)
        r = GateResult(blast_radius=["rolling restart of Deployment/api (1 pod)"])
        r.add("allowlist", True, "ok")
        if len(self.calls) <= self.fails:
            r.add("simulation", False, "sandbox said no", reproduced=self.reproduced, fixed=False)
        else:
            r.add("simulation", True, "reproduced; healthy", reproduced=True, fixed=True)
        return r


async def test_not_reproduced_goes_back_to_the_investigation(make):  # noqa: F811
    llm, gate = FakeLLM(), SimGate(reproduced=False)
    m, store, host, notifier = make(llm=llm, gate=gate)
    await m.on_signal(sig())
    await wait_state(store, 1, {"AWAITING_APPROVAL"})
    assert llm.fixer_calls == 0  # no new edit was asked for: the diagnosis was in doubt
    assert len(llm.feedback) == 2 and "problem did NOT appear" in llm.feedback[1]
    assert gate.calls[0]["workload"] == "api" and "OOMKilled" in gate.calls[0]["symptoms"]
    assert any(s["kind"] == "simulation" for s in store.steps(1))


async def test_reproduced_but_not_fixed_asks_for_another_fix(make):  # noqa: F811
    llm, gate = FakeLLM(), SimGate(reproduced=True)
    m, store, host, notifier = make(llm=llm, gate=gate)
    await m.on_signal(sig())
    await wait_state(store, 1, {"AWAITING_APPROVAL"})
    assert llm.fixer_calls == 1 and len(llm.feedback) == 1  # FIXER corrected it within the same diagnosis


async def test_a_fix_the_sandbox_never_accepts_is_escalated(make):  # noqa: F811
    m, store, host, notifier = make(gate=SimGate(reproduced=True, fails=99))
    await m.on_signal(sig())
    inc = await wait_state(store, 1, {"ESCALATED"})
    assert notifier.approvals == [] and host.merged == []  # nobody was asked to approve an unproven fix
    assert "no acceptable fix" in [t for t in store.transitions(1)][-1]["note"]


def startup_probe_event(ago: float) -> dict:
    return {"metadata": {"name": "api-59485497f7-6mnp2.1", "namespace": "s"}, "involvedObject": {"kind": "Pod", "name": "api-59485497f7-6mnp2"},
            "type": "Warning", "reason": "Unhealthy", "count": 1, "lastTimestamp": iso(ago),
            "message": 'Readiness probe failed: Get "http://10.244.0.56:8080/healthz": connect: connection refused'}


def api_pod(ready_ago: float | None) -> dict:
    cond = {"type": "Ready", "status": "True" if ready_ago is not None else "False",
            "lastTransitionTime": iso(ready_ago if ready_ago is not None else 50)}
    return {"metadata": {"name": "api-59485497f7-6mnp2", "namespace": "s", "labels": {"app": "api"}, "creationTimestamp": iso(50)},
            "status": {"phase": "Running", "conditions": [cond],
                       "containerStatuses": [{"name": "api", "ready": ready_ago is not None, "restartCount": 0,
                                              "state": {"running": {}}}]}}


def test_a_startup_probe_failure_does_not_fail_a_fix_once_the_pod_is_ready():
    # Found in a live run: the fixed copy failed its first readiness probe while starting, and that one
    # event kept the fix "still failing" for the whole window, so a correct fix was escalated.
    now = time.time()
    ev = startup_probe_event(ago=40)
    assert problems([api_pod(ready_ago=None)], [], [], [ev], "api", now, since=now - 60)   # still failing: live
    assert problems([api_pod(ready_ago=20)], [], [], [ev], "api", now, since=now - 60) == []
