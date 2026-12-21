"""Cluster actions: the small, fixed set of changes Devon may make directly, for problems that
live in runtime state rather than in git (a wedged pod, a failed Job, evicted pods).

The rule: if it's declared in git, fix it in git; if it's runtime state, an action may fix it.
`check` is deterministic, like gate/allowlist.py: it works on a snapshot of the cluster, never
trusts the model's proposal, and either plans every action or refuses all of them.
`Actor` carries out a plan with the devon-actor identity."""

from __future__ import annotations

from pathlib import Path

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

from agent.complexity import Assessment
from agent.detect import workload_of_pod
from agent.kube import NAME_RE

ACTIONS = {"delete_pod", "delete_failed_job", "delete_evicted_pods"}
# Controllers that recreate a deleted pod.
RECREATING_OWNERS = {"ReplicaSet", "StatefulSet", "DaemonSet"}
NEVER = "deleting a PersistentVolumeClaim is never done automatically: it destroys data. A person must do it."


def _ready(pod: dict) -> bool:
    return any(c.get("type") == "Ready" and c.get("status") == "True"
               for c in (pod.get("status") or {}).get("conditions") or [])


def _terminating(pod: dict) -> bool:
    return bool(pod["metadata"].get("deletionTimestamp"))


def _evicted(pod: dict) -> bool:
    st = pod.get("status") or {}
    return st.get("phase") == "Failed" and st.get("reason") == "Evicted"


def _workload(pod: dict) -> str | None:
    """The workload that recreates this pod, e.g. Deployment/api, or None if nothing would."""
    owner = next((o for o in pod["metadata"].get("ownerReferences") or [] if o.get("controller")), None)
    if not owner or owner.get("kind") not in RECREATING_OWNERS:
        return None
    if owner["kind"] == "ReplicaSet":
        h = (pod["metadata"].get("labels") or {}).get("pod-template-hash")
        if h and owner["name"].endswith(f"-{h}"):
            return f"Deployment/{owner['name'].removesuffix(f'-{h}')}"
    return f"{owner['kind']}/{owner['name']}"


def _job_failed(job: dict) -> bool:
    return any(c.get("type") == "Failed" and c.get("status") == "True"
               for c in (job.get("status") or {}).get("conditions") or [])


def _step(kind: str, obj: dict, namespace: str, reason: str) -> dict:
    m = obj["metadata"]
    return {"kind": kind, "namespace": namespace, "name": m["name"], "uid": m.get("uid"), "reason": reason}


def describe(step: dict) -> str:
    return f"delete {step['kind']}/{step['name']}"


def check(actions: list, namespace: str, watched: list[str], pods: list[dict], jobs: list[dict],
          workload: str | None = None) -> tuple[list[dict], list[str]]:
    """Turn proposed actions into concrete deletions, or explain why not.

    `actions` is the model's list of {type, target, reason}; `pods` and `jobs` are a fresh snapshot
    of `namespace`. `workload` is the incident's workload (e.g. "api"): when given, delete_pod may
    only touch that workload's pods, so text the model read in a log cannot point it at another one.
    Returns (steps, problems); any problem means nothing may be done."""
    problems: list[str] = []
    steps: list[dict] = []
    if namespace not in watched:
        return [], [f"namespace {namespace!r} is not watched by this Devon"]
    pod_by_name = {p["metadata"]["name"]: p for p in pods}
    job_by_name = {j["metadata"]["name"]: j for j in jobs}
    touched_workloads: set[str] = set()
    seen: set[tuple[str, str]] = set()

    for a in actions:
        if not isinstance(a, dict):
            problems.append(f"not an action: {a!r}")
            continue
        typ, target = str(a.get("type") or ""), str(a.get("target") or "")
        reason = str(a.get("reason") or "")
        kind, _, name = target.partition("/")
        if "persistentvolumeclaim" in typ.lower() or "pvc" in typ.lower() or kind == "PersistentVolumeClaim":
            problems.append(NEVER)
            continue
        if typ not in ACTIONS:
            problems.append(f"{typ or 'missing type'}: not an allowed action (allowed: {', '.join(sorted(ACTIONS))})")
            continue
        # delete_evicted_pods covers the whole namespace, whatever its target says.
        once = (typ, "" if typ == "delete_evicted_pods" else target)
        if once in seen:
            problems.append(f"{typ} {target}: proposed twice")
            continue
        seen.add(once)

        if typ == "delete_evicted_pods":
            evicted = [p for p in pods if _evicted(p) and not _terminating(p)]
            if not evicted:
                problems.append(f"delete_evicted_pods: there are no evicted pods in {namespace}")
            steps += [_step("Pod", p, namespace, reason or "evicted pod cleanup") for p in evicted]
            continue

        want = "Pod" if typ == "delete_pod" else "Job"
        if kind != want or not NAME_RE.match(name):
            problems.append(f"{typ}: target must be {want}/<name>, got {target!r}")
            continue

        if typ == "delete_failed_job":
            job = job_by_name.get(name)
            if job is None:
                problems.append(f"{target}: no such Job in {namespace}")
            elif not _job_failed(job):
                problems.append(f"{target}: the Job has not failed; only failed Jobs may be deleted")
            else:
                steps.append(_step("Job", job, namespace, reason))
            continue

        pod = pod_by_name.get(name)
        if pod is None:
            problems.append(f"{target}: no such pod in {namespace}")
            continue
        if _terminating(pod):
            problems.append(f"{target}: already being deleted")
            continue
        wl = _workload(pod)
        if wl is None:
            problems.append(f"{target}: no controller would recreate it, so deleting it would lose it")
            continue
        # The incident names its workload by app label or controller name (detect.workload_of_pod).
        if workload is not None and workload.split("/")[-1] not in (workload_of_pod(pod), wl.split("/", 1)[1]):
            problems.append(f"{target}: it belongs to {wl}, not to this incident's workload ({workload})")
            continue
        if wl in touched_workloads:
            problems.append(f"{target}: only one pod of {wl} may be deleted at a time")
            continue
        siblings = [p for p in pods if p is not pod and _workload(p) == wl]
        if any(_terminating(p) for p in siblings):
            problems.append(f"{target}: another pod of {wl} is already being replaced; wait for it")
            continue
        if _ready(pod) and not any(_ready(p) and not _terminating(p) for p in siblings):
            problems.append(f"{target}: it is the last ready pod of {wl}")
            continue
        touched_workloads.add(wl)
        steps.append(_step("Pod", pod, namespace, reason))

    if problems:
        return [], problems
    # A pod named by delete_pod may also be evicted; delete it once.
    unique = {(s["kind"], s["name"]): s for s in reversed(steps)}
    return [s for s in steps if unique[(s["kind"], s["name"])] is s], []


def action_scope(proposed: list, steps: list[dict], pods: list[dict], workload: str) -> Assessment:
    """Classify a validated plan using the same snapshot as check()."""
    if len(proposed) != 1 or len(steps) != 1 or proposed[0].get("type") != "delete_pod":
        return Assessment("complex", "Job deletion, namespace cleanup and multi-step plans require review.")
    target = next((p for p in pods if p["metadata"]["name"] == steps[0]["name"]), None)
    if not target or not steps[0].get("uid") or _workload(target) != f"Deployment/{workload}":
        return Assessment("complex", "No UID-bound pod of this Deployment was identified.")
    if any("persistentVolumeClaim" in v for v in (target.get("spec") or {}).get("volumes") or []):
        return Assessment("complex", "The pod mounts persistent storage.")
    status = target.get("status") or {}
    unready = any(c.get("type") == "Ready" and c.get("status") == "False" for c in status.get("conditions") or [])
    peers = [p for p in pods if p is not target and _workload(p) == _workload(target)]
    if status.get("phase") != "Running" or not unready or not peers or not all(_ready(p) for p in peers):
        return Assessment("moderate", "Expected one unready running pod with healthy siblings.")
    return Assessment("simple", "One unready Deployment pod has a UID and healthy siblings.")


class Actor:
    """Carries out checked steps as devon-actor. Each delete names the object's uid, so a pod
    recreated with the same name since the check (StatefulSets do that) is never deleted by mistake."""

    def __init__(self, core: client.CoreV1Api, batch: client.BatchV1Api):
        self.core, self.batch = core, batch

    @classmethod
    def from_kubeconfig(cls, kubeconfig: Path) -> "Actor":
        api = config.new_client_from_config(config_file=str(kubeconfig))
        return cls(client.CoreV1Api(api), client.BatchV1Api(api))

    def run(self, step: dict) -> str:
        """Sync; call via asyncio.to_thread. Returns what happened. An object that is already gone,
        or was replaced under the same name, is left alone and is not an error; anything else the
        API refuses (403, ...) raises."""
        if step["kind"] not in ("Pod", "Job"):
            raise ValueError(f"unknown step kind {step['kind']!r}")
        pre = client.V1Preconditions(uid=step["uid"]) if step.get("uid") else None
        try:
            if step["kind"] == "Pod":
                self.core.delete_namespaced_pod(step["name"], step["namespace"], body=client.V1DeleteOptions(preconditions=pre))
            else:
                # Background propagation removes the Job's pods too.
                self.batch.delete_namespaced_job(step["name"], step["namespace"], body=client.V1DeleteOptions(
                    preconditions=pre, propagation_policy="Background"))
        except ApiException as e:
            if e.status == 404:
                return "already gone"
            if e.status == 409:
                return "replaced since the check; left alone"
            raise
        return "deleted"
