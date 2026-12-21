"""Simulate a fix before anyone sees it (feature C).

The current manifests (the broken state) and the manifests with the proposed fix are deployed side by
side into two throwaway namespaces, devon-sim-<incident>-<n>-main and -fix, as the devon-sim identity.
For a short window Devon watches both with the same rules as its detectors:

  reproduced  the workload shows a problem in -main      (proves the diagnosis)
  fixed       the workload rolls out and stays healthy in -fix   (proves the fix)

The result is gate check #7 (agent/gate/validate.py). If it doesn't hold, the manager feeds it back to
the model like any failed check (agent/manager.py), so a wrong fix is caught before approval.

What is not copied: Namespace objects, monitoring objects (they would raise duplicate alerts),
cluster-scoped objects, and NodePorts (turned into ClusterIP so they don't collide with the real app).
Traffic, data in volumes and node pressure are not the same as production; PVC faults are not simulated.

Safety: devon-sim can create and delete namespaces and write workloads, and a ValidatingAdmissionPolicy
(infra/rbac/sim.yaml) limits every write it makes to devon-sim-* namespaces. Before the first simulation
the agent checks that the policy is in force; if a write outside the sandbox would be allowed, it refuses
to simulate. The model never gets this identity.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from agent import detect
from agent.ingest.detectors import ProbeTarget
from agent.kube import Kube, kubectl

log = logging.getLogger("devon.simulate")

PREFIX = "devon-sim-"
LABEL = "devon.dev/sim"
# Namespaced kinds copied into the sandbox; anything else is left out and reported.
COPIED = {"ConfigMap", "Service", "Deployment", "StatefulSet", "DaemonSet", "PersistentVolumeClaim", "NetworkPolicy",
          "Job", "CronJob", "ServiceAccount"}
MONITORING = {"PodMonitor", "ServiceMonitor", "PrometheusRule"}
# Symptoms that never show up while a healthy workload starts, so they count as reproduced at once.
HARD_SYMPTOMS = {"OOMKilled", "CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError",
                 "CreateContainerError", "InvalidImageName", "RunContainerError", "FailedScheduling", "RolloutStuck"}
NOT_SIMULATED_CLASSES = {"pvc_size": "PVC size and fill level depend on real data, which the sandbox doesn't have"}
QUOTA = {"pods": "12", "limits.memory": "4Gi", "requests.storage": "5Gi", "persistentvolumeclaims": "4"}


class SimulationUnavailable(RuntimeError):
    """The sandbox can't be used (identity missing, guard policy missing, cluster error)."""


@dataclass
class SimResult:
    skipped: bool = False          # nothing was run; `reason` says why
    reason: str = ""               # "disabled" | "not simulated" | "unavailable"
    reproduced: bool | None = None
    fixed: bool | None = None
    detail: str = ""
    seconds: float = 0.0
    not_copied: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.skipped or bool(self.reproduced and self.fixed)

    def check(self) -> dict:
        """Gate check #7, in the shape agreed in HANDOFF.md (P4)."""
        return {"name": "simulation", "ok": self.ok, "detail": self.detail, "reproduced": self.reproduced,
                "fixed": self.fixed, "skipped": self.skipped, "reason": self.reason,
                "seconds": round(self.seconds), "not_copied": self.not_copied}


def skipped(reason: str, detail: str) -> SimResult:
    return SimResult(skipped=True, reason=reason, detail=detail)


# --- manifests ------------------------------------------------------------------

def rewrite(rendered: str, namespace: str) -> tuple[list[dict], list[str]]:
    """Rendered app manifests -> objects for the sandbox namespace, plus what was left out."""
    out, left_out = [], []
    for d in yaml.safe_load_all(rendered):
        if not isinstance(d, dict) or not d.get("kind"):
            continue
        kind, name = d["kind"], (d.get("metadata") or {}).get("name", "?")
        if kind not in COPIED:
            if kind != "Namespace":
                left_out.append(f"{kind}/{name}" + (" (monitoring)" if kind in MONITORING else ""))
            continue
        meta = d.setdefault("metadata", {})
        meta["namespace"] = namespace
        ann = {k: v for k, v in (meta.get("annotations") or {}).items() if not k.startswith("argocd.argoproj.io/")}
        if ann:
            meta["annotations"] = ann
        else:
            meta.pop("annotations", None)
        if kind == "Service":
            spec = d.setdefault("spec", {})
            spec.pop("externalIPs", None)  # would pull real traffic for those addresses into the sandbox
            if spec.get("type") in ("NodePort", "LoadBalancer"):
                spec["type"] = "ClusterIP"
                for p in spec.get("ports") or []:
                    p.pop("nodePort", None)
                spec.pop("externalTrafficPolicy", None)
        out.append(d)
    return out, left_out


def sandbox_objects(namespace: str, incident_id: int) -> list[dict]:
    """The namespace itself (labelled, which the guard policy requires) and a quota so a simulation
    can't starve the real app."""
    labels = {LABEL: "true", "devon.dev/incident": str(incident_id)}
    return [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace, "labels": labels}},
        {"apiVersion": "v1", "kind": "ResourceQuota", "metadata": {"name": "devon-sim", "namespace": namespace},
         "spec": {"hard": dict(QUOTA)}},
    ]


# --- judging ----------------------------------------------------------------------

def problems(pods: list[dict], deps: list[dict], slices: list[dict], events: list[dict], workload: str,
             now: float, since: float = 0.0) -> list[tuple[str, str]]:
    """(symptom, summary) for `workload` from the same rules the detectors use. Events older than
    `since`, events about pods that are gone, and probe/back-off events of a pod that has been Ready
    since are ignored (the same rule as the detectors' sweep)."""
    sigs = []
    by_name = {p["metadata"]["name"]: p for p in pods}
    for p in pods:
        sigs += detect.pod_signals(p, now)
    for d in deps:
        sigs += detect.deployment_signals(d)
    for es in slices:
        if s := detect.endpointslice_signal(es):
            sigs.append(s)
    for ev in events:
        s = detect.event_signal(ev, now)
        # Stale pod events: the pod is gone or terminating, or it failed probes / backed off and has been
        # Ready since. A fresh copy's start-up probe failures stay "fresh" for EVENT_FRESH_S (180 s), as long
        # as the whole window: without this a fix whose pods came up Ready was judged "still failing" (found live).
        if not s or s.ts < since or detect.stale_pod_event(s, by_name):
            continue
        sigs.append(s)
    return list(dict.fromkeys((s.symptom, s.summary) for s in sigs if s.workload == workload))


def rollout_done(deps: list[dict], workload: str) -> bool | None:
    """True once the workload's Deployment is fully rolled out; None if it isn't a Deployment."""
    d = next((d for d in deps if d["metadata"]["name"] == workload), None)
    if d is None:
        return None
    spec, st = d.get("spec") or {}, d.get("status") or {}
    want = spec.get("replicas", 1)
    return (st.get("observedGeneration", 0) >= d["metadata"].get("generation", 0)
            and (st.get("updatedReplicas") or 0) == want and (st.get("availableReplicas") or 0) == want)


@dataclass
class Judge:
    """Decides reproduced/fixed from successive observations. Kept free of I/O so it can be tested."""
    workload: str
    incident_symptoms: set[str]
    settle_s: float = 30.0     # Unavailable / NoEndpoints are normal while a fresh copy starts
    healthy_s: float = 30.0    # the fix must stay clean this long after its rollout
    start: float = field(default_factory=time.time)
    reproduced: bool = False
    seen: dict[str, str] = field(default_factory=dict)   # symptom -> summary, in -main
    _soft_streak: int = 0
    rolled_out_at: float | None = None
    clean_since: float | None = None
    last_fix_problem: str = ""

    def observe_main(self, found: list[tuple[str, str]], now: float, control: set[str] | None = None) -> None:
        """`control`: symptoms the -fix copy shows at the same moment. Both copies start from scratch side by
        side, so a soft symptom they share (probes failing while redis waits for its volume, say) is the
        sandbox starting up, not the fault. Hard symptoms count regardless."""
        hard = any(sym in HARD_SYMPTOMS for sym, _ in found)
        soft = [(s, m) for s, m in found if s not in HARD_SYMPTOMS and s not in (control or set())]
        for sym, summary in [f for f in found if f[0] in HARD_SYMPTOMS] + soft:
            self.seen.setdefault(sym, summary)
        # A soft symptom (not ready, no endpoints, probe failing) only counts after start-up, twice in a row,
        # and only if the control copy doesn't have it too.
        self._soft_streak = self._soft_streak + 1 if soft and now - self.start >= self.settle_s else 0
        if hard or self._soft_streak >= 2:
            self.reproduced = True

    def observe_fix(self, found: list[tuple[str, str]], rolled_out: bool | None, now: float) -> None:
        if rolled_out is False:
            self.clean_since = None
            return
        if self.rolled_out_at is None:
            self.rolled_out_at = now
        if found:
            self.clean_since = None
            self.last_fix_problem = "; ".join(s for _, s in found)[:400]
        elif self.clean_since is None:
            self.clean_since = now

    def fixed(self, now: float) -> bool:
        return self.clean_since is not None and now - self.clean_since >= self.healthy_s

    def summary(self) -> str:
        if not self.reproduced:
            return "not reproduced: the current manifests ran without a problem for " + self.workload
        same = sorted(set(self.seen) & self.incident_symptoms)
        if same:
            return f"reproduced in the sandbox: {', '.join(same)} (same as the incident)"
        return f"reproduced in the sandbox: {', '.join(sorted(self.seen))} (the incident showed {', '.join(sorted(self.incident_symptoms)) or 'n/a'})"


# --- the sandbox ----------------------------------------------------------------------

class Simulator:
    def __init__(self, kubeconfig: Path, probes: list[str], window_s: int = 90, healthy_s: int = 30,
                 poll_s: float = 5.0, max_age_s: int = 600):
        self.kubeconfig = Path(kubeconfig)
        self.probe_specs, self.window_s, self.healthy_s, self.poll_s = probes, window_s, healthy_s, poll_s
        self.max_age_s = max_age_s
        self._kube: Kube | None = None
        self._guard_checked = 0.0

    @property
    def kube(self) -> Kube:
        if self._kube is None:
            if not self.kubeconfig.exists():
                raise SimulationUnavailable(f"no devon-sim identity ({self.kubeconfig.name} missing; run make kubeconfigs)")
            self._kube = Kube(self.kubeconfig)
        return self._kube

    async def check_guard(self) -> None:
        """Refuse to simulate unless the admission policy keeps devon-sim inside devon-sim-* namespaces:
        a server-side dry run of a write elsewhere must be denied."""
        if time.time() - self._guard_checked < 600:
            return
        rc, out = await kubectl(self.kubeconfig, "create", "configmap", "devon-sim-guard-check", "-n", "default",
                                "--dry-run=server", "-o", "name", timeout=20)
        if rc == 0:
            raise SimulationUnavailable("the sandbox guard policy is not in force (devon-sim could write outside "
                                        "devon-sim-* namespaces); apply infra/rbac/sim.yaml")
        if "devon-sim may only write" not in out and "forbidden" not in out.lower():
            raise SimulationUnavailable(f"could not check the sandbox guard: {out.strip()[:200]}")
        self._guard_checked = time.time()

    async def _apply(self, docs: list[dict]) -> None:
        text = "---\n".join(yaml.safe_dump(d, sort_keys=False) for d in docs)
        rc, out = await kubectl(self.kubeconfig, "apply", "--server-side", "--field-manager=devon-sim", "-f", "-",
                                stdin=text, timeout=60)
        if rc != 0:
            raise SimulationUnavailable(f"could not create the sandbox: {out.strip()[-400:]}")

    async def _delete(self, *namespaces: str) -> None:
        for ns in namespaces:
            if not ns.startswith(PREFIX):
                continue
            rc, out = await kubectl(self.kubeconfig, "delete", "namespace", ns, "--wait=false", "--ignore-not-found",
                                    timeout=30)
            if rc != 0:
                log.warning("could not delete sandbox %s: %s (the sweep will retry)", ns, out.strip()[:200])

    def _observe(self, ns: str, workload: str, since: float) -> tuple[list[tuple[str, str]], bool | None]:
        k, now = self.kube, time.time()
        pods, deps = k.pods(ns), k.deployments(ns)
        found = problems(pods, deps, k.endpointslices(ns), k.events(ns), workload, now, since)
        for spec in self.probe_specs:
            t = ProbeTarget.parse(spec)
            if t.workload != workload:
                continue
            try:
                code, body = k.service_get(ns, t.service, t.path, timeout=4)
                ok = 200 <= code < 400
            except Exception as e:  # ApiException for non-2xx, connection errors while starting
                ok, code, body = False, getattr(e, "status", "error"), ""
            if not ok:
                found.append(("ProbeFailed", f"GET {t.service}{t.path} -> {code} {str(body)[:80]}".strip()))
        return found, rollout_done(deps, workload)

    async def run(self, incident_id: int, attempt: int, old_render: str, new_render: str, workload: str,
                  symptoms: set[str], fix_class: str = "") -> SimResult:
        if fix_class in NOT_SIMULATED_CLASSES:
            return skipped("not simulated", f"not simulated: {NOT_SIMULATED_CLASSES[fix_class]}")
        if workload.startswith(("pvc/", "node/", "argocd/")):
            return skipped("not simulated", f"not simulated: {workload} is not a workload the sandbox can copy")
        started = time.time()
        tag = secrets.token_hex(2)
        ns_main, ns_fix = f"{PREFIX}{incident_id}-{attempt}-{tag}-main", f"{PREFIX}{incident_id}-{attempt}-{tag}-fix"
        try:
            await self.check_guard()
            main_docs, left_out = rewrite(old_render, ns_main)
            fix_docs, _ = rewrite(new_render, ns_fix)
            if not any(d["metadata"]["name"] == workload for d in fix_docs):
                return skipped("not simulated", f"not simulated: {workload} is not in the rendered manifests")
            await self._apply(sandbox_objects(ns_main, incident_id) + sandbox_objects(ns_fix, incident_id))
            await self._apply(main_docs + fix_docs)
            judge = Judge(workload, set(symptoms), settle_s=min(30.0, self.window_s / 3), healthy_s=self.healthy_s,
                          start=time.time())
            deadline = judge.start + self.window_s
            while True:
                await asyncio.sleep(self.poll_s)
                now = time.time()
                f_found, rolled = await asyncio.to_thread(self._observe, ns_fix, workload, judge.start)
                m_found, _ = await asyncio.to_thread(self._observe, ns_main, workload, judge.start)
                judge.observe_main(m_found, now, control={s for s, _ in f_found})
                judge.observe_fix(f_found, rolled, now)
                if (judge.reproduced and judge.fixed(now)) or now >= deadline:
                    break
            fixed = judge.fixed(time.time())
            took = time.time() - started
            if fixed:
                fix_detail = f"with the fix: healthy for {int(time.time() - judge.clean_since)}s"
            elif judge.rolled_out_at is None:
                fix_detail = f"with the fix: {workload} did not finish rolling out in {self.window_s}s"
            else:
                fix_detail = f"with the fix: still failing: {judge.last_fix_problem or 'not healthy long enough'}"
            detail = f"{judge.summary()}; {fix_detail} (sandbox run took {int(took)}s)"
            if left_out:
                detail += f". Not copied: {', '.join(left_out[:6])}"
            return SimResult(reproduced=judge.reproduced, fixed=fixed, detail=detail, seconds=took, not_copied=left_out)
        except SimulationUnavailable as e:
            return SimResult(skipped=True, reason="unavailable", detail=f"simulation unavailable: {e}",
                             seconds=time.time() - started)
        except Exception as e:
            log.exception("simulation for #%d failed", incident_id)
            return SimResult(skipped=True, reason="unavailable",
                             detail=f"simulation unavailable: {type(e).__name__}: {str(e)[:200]}",
                             seconds=time.time() - started)
        finally:
            await self._delete(ns_main, ns_fix)

    # --- orphans ----------------------------------------------------------------------
    def stale_namespaces(self, namespaces: list[dict], now: float) -> list[str]:
        out = []
        for ns in namespaces:
            meta = ns.get("metadata") or {}
            name = meta.get("name", "")
            if not name.startswith(PREFIX) or (meta.get("labels") or {}).get(LABEL) != "true":
                continue
            created = detect.parse_ts(meta.get("creationTimestamp")) or now
            if now - created > self.max_age_s and not meta.get("deletionTimestamp"):
                out.append(name)
        return out

    async def sweep(self) -> list[str]:
        """Delete sandboxes left behind by an agent that died mid-simulation."""
        k = self.kube
        nss = await asyncio.to_thread(lambda: k.plain_list(k.core.list_namespace(label_selector=f"{LABEL}=true")))
        stale = self.stale_namespaces(nss, time.time())
        await self._delete(*stale)
        if stale:
            log.info("deleted %d orphaned sandbox namespace(s): %s", len(stale), ", ".join(stale))
        return stale


async def run_sim_sweep(sim: Simulator, interval: int) -> None:
    while True:
        try:
            await sim.sweep()
        except SimulationUnavailable:
            return  # no sandbox identity: nothing can have been left behind by this agent
        except Exception as e:
            log.warning("sandbox sweep failed: %s", e)
        await asyncio.sleep(interval)
