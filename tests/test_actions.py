"""Cluster-action allowlist: what Devon may delete directly, and what it must never touch."""

import pytest
from kubernetes.client.exceptions import ApiException

from agent.actions import NEVER, Actor, check


def pod(name, wl="api", ready=True, owner="ReplicaSet", terminating=False, evicted=False, uid=None):
    h = "7b5c9"
    meta = {"name": name, "uid": uid or f"uid-{name}", "labels": {"pod-template-hash": h}}
    if owner:
        meta["ownerReferences"] = [{"kind": owner, "name": f"{wl}-{h}" if owner == "ReplicaSet" else wl, "controller": True}]
    if terminating:
        meta["deletionTimestamp"] = "2026-12-20T10:00:00Z"
    status = {"phase": "Failed", "reason": "Evicted"} if evicted else \
        {"phase": "Running", "conditions": [{"type": "Ready", "status": "True" if ready else "False"}]}
    return {"metadata": meta, "status": status}


def job(name, failed=True):
    return {"metadata": {"name": name, "uid": f"uid-{name}"},
            "status": {"conditions": [{"type": "Failed", "status": "True"}] if failed else []}}


WEDGED = [pod("api-1", ready=False), pod("api-2"), pod("api-3"), pod("redis-0", wl="redis", owner="StatefulSet")]


def run(actions, pods=WEDGED, jobs=(), ns="demo"):
    return check(actions, ns, ["demo"], list(pods), list(jobs))


def act(typ, target):
    return {"type": typ, "target": target, "reason": "r"}


def test_wedged_pod_is_deleted():
    steps, problems = run([act("delete_pod", "Pod/api-1")])
    assert problems == [] and steps == [{"kind": "Pod", "namespace": "demo", "name": "api-1", "uid": "uid-api-1", "reason": "r"}]


def test_ready_pod_with_ready_siblings_is_allowed():
    assert run([act("delete_pod", "Pod/api-2")])[1] == []


@pytest.mark.parametrize("actions, pods, expected", [
    ([act("delete_pvc", "PersistentVolumeClaim/data")], WEDGED, NEVER),
    ([act("delete_pod", "PersistentVolumeClaim/data")], WEDGED, NEVER),
    ([act("delete_persistentvolumeclaim", "data")], WEDGED, NEVER),
    ([act("delete_deployment", "Deployment/api")], WEDGED, "not an allowed action"),
    ([act("rollout_restart", "Deployment/api")], WEDGED, "not an allowed action"),
    ([{"target": "Pod/api-1"}], WEDGED, "missing type"),
    (["delete everything"], WEDGED, "not an action"),
    ([act("delete_pod", "Job/api-1")], WEDGED, "target must be Pod/<name>"),
    ([act("delete_pod", "Pod/../x")], WEDGED, "target must be Pod/<name>"),
    ([act("delete_pod", "Pod/nope")], WEDGED, "no such pod"),
    ([act("delete_pod", "Pod/solo")], [pod("solo", owner=None)], "no controller would recreate it"),
    ([act("delete_pod", "Pod/job-pod")], [pod("job-pod", owner="Job")], "no controller would recreate it"),
    ([act("delete_pod", "Pod/api-1"), act("delete_pod", "Pod/api-2")], WEDGED, "only one pod of Deployment/api"),
    ([act("delete_pod", "Pod/api-1")], [pod("api-1", ready=False), pod("api-2", terminating=True), pod("api-3")],
     "already being replaced"),
    ([act("delete_pod", "Pod/api-1")], [pod("api-1", terminating=True), pod("api-2")], "already being deleted"),
    ([act("delete_pod", "Pod/api-2")], [pod("api-1", ready=False), pod("api-2")], "last ready pod of Deployment/api"),
    ([act("delete_pod", "Pod/redis-0")], WEDGED, "last ready pod of StatefulSet/redis"),
    ([act("delete_pod", "Pod/api-1"), act("delete_pod", "Pod/api-1")], WEDGED, "proposed twice"),
    ([act("delete_evicted_pods", "Namespace/demo")], WEDGED, "no evicted pods"),
])
def test_refused(actions, pods, expected):
    steps, problems = run(actions, pods)
    assert steps == [] and any(expected in p for p in problems), problems


def test_any_refusal_refuses_the_whole_plan():
    steps, problems = run([act("delete_pod", "Pod/api-1"), act("delete_pvc", "PersistentVolumeClaim/data")])
    assert steps == [] and problems == [NEVER]


def test_unwatched_namespace_is_refused():
    steps, problems = run([act("delete_pod", "Pod/api-1")], ns="kube-system")
    assert steps == [] and "not watched" in problems[0]


def test_pods_of_different_workloads_may_go_together():
    pods = WEDGED + [pod("web-1", wl="web", ready=False), pod("web-2", wl="web")]
    steps, problems = run([act("delete_pod", "Pod/api-1"), act("delete_pod", "Pod/web-1")], pods)
    assert problems == [] and [s["name"] for s in steps] == ["api-1", "web-1"]


def test_failed_job_is_deleted_and_running_job_is_not():
    jobs = [job("migrate"), job("backup", failed=False)]
    assert run([act("delete_failed_job", "Job/migrate")], jobs=jobs)[0][0]["name"] == "migrate"
    assert "has not failed" in run([act("delete_failed_job", "Job/backup")], jobs=jobs)[1][0]
    assert "no such Job" in run([act("delete_failed_job", "Job/gone")], jobs=jobs)[1][0]


def test_evicted_pods_are_all_cleaned_up():
    pods = WEDGED + [pod("api-old1", evicted=True), pod("api-old2", evicted=True)]
    steps, problems = run([act("delete_evicted_pods", "Namespace/demo")], pods)
    assert problems == [] and [s["name"] for s in steps] == ["api-old1", "api-old2"]


def test_delete_pod_is_limited_to_the_incident_workload():
    pods = WEDGED + [pod("web-1", wl="web", ready=False), pod("web-2", wl="web")]
    assert check([act("delete_pod", "Pod/api-1")], "demo", ["demo"], pods, [], "api")[1] == []
    steps, problems = check([act("delete_pod", "Pod/web-1")], "demo", ["demo"], pods, [], "api")
    assert steps == [] and "not to this incident's workload (api)" in problems[0]


def test_evicted_cleanup_is_planned_once():
    pods = WEDGED + [pod("api-old1", evicted=True), pod("api-old2", evicted=True)]
    twice = [act("delete_evicted_pods", "Namespace/demo"), act("delete_evicted_pods", "Namespace/other")]
    assert "proposed twice" in run(twice, pods)[1][0]
    steps, problems = run([act("delete_pod", "Pod/api-old1"), act("delete_evicted_pods", "Namespace/demo")], pods)
    assert problems == [] and sorted(s["name"] for s in steps) == ["api-old1", "api-old2"]


class FakeApi:
    def __init__(self, status=None): self.calls, self.status = [], status
    def _call(self, *c):
        self.calls.append(c)
        if self.status:
            raise ApiException(status=self.status, reason="refused")
    def delete_namespaced_pod(self, name, ns, body): self._call("pod", name, ns, body)
    def delete_namespaced_job(self, name, ns, body): self._call("job", name, ns, body)


@pytest.mark.parametrize("status, outcome", [(None, "deleted"), (404, "already gone"), (409, "replaced since the check")])
def test_actor_reports_what_happened(status, outcome):
    actor = Actor(FakeApi(status), FakeApi(status))
    assert outcome in actor.run({"kind": "Pod", "namespace": "demo", "name": "api-1", "uid": "u1"})


def test_actor_raises_when_the_api_refuses():
    with pytest.raises(ApiException):
        Actor(FakeApi(403), FakeApi(403)).run({"kind": "Job", "namespace": "demo", "name": "migrate", "uid": "u2"})


def test_actor_deletes_by_uid():
    core, batch = FakeApi(), FakeApi()
    actor = Actor(core, batch)
    actor.run({"kind": "Pod", "namespace": "demo", "name": "api-1", "uid": "u1"})
    actor.run({"kind": "Job", "namespace": "demo", "name": "migrate", "uid": "u2"})
    (_, name, ns, body), = core.calls
    assert (name, ns, body.preconditions.uid) == ("api-1", "demo", "u1")
    (_, name, _, body), = batch.calls
    assert name == "migrate" and body.preconditions.uid == "u2" and body.propagation_policy == "Background"
    with pytest.raises(ValueError):
        actor.run({"kind": "PersistentVolumeClaim", "namespace": "demo", "name": "data"})
