"""Classify the actual change. Only the agent can assign a complexity level."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from agent.gate.allowlist import diff_paths, parse_quantity

MAX_SIMPLE_REPLICAS = 3
CONTAINER = "spec.template.spec.containers[*]."
LIMIT = CONTAINER + "resources.limits.memory"
REQUEST = CONTAINER + "resources.requests.memory"
PROBES = {CONTAINER + p + ".httpGet.path" for p in ("livenessProbe", "readinessProbe")}


@dataclass(frozen=True)
class Assessment:
    level: Literal["simple", "moderate", "complex"]
    reason: str


def confidence(value) -> float | None:
    """Only JSON numbers in [0, 1]. This also excludes bool, NaN and infinity."""
    return float(value) if type(value) in (int, float) and 0 <= value <= 1 else None


def rendered_scope(before: dict, after: dict, incident: dict) -> Assessment:
    """Use the complete Kustomize output. A candidate still needs proof from Git."""
    changed = [k for k in before.keys() | after.keys() if before.get(k) != after.get(k)]
    if len(changed) != 1:
        return Assessment("complex", f"The render changes {len(changed)} objects. Review the full impact.")
    key = changed[0]
    kind, name, namespace = key
    if key not in before or key not in after:
        return Assessment("complex", f"The fix creates or removes a {kind}.")
    if kind == "ConfigMap":
        return Assessment("moderate", "Configuration values need application context.")
    if kind != "Deployment":
        return Assessment("complex", f"A change to {kind} requires review.")
    if not namespace or namespace != incident.get("namespace") or name != incident.get("workload"):
        return Assessment("complex", "The changed Deployment does not match this incident's namespace and workload.")

    old, new = before[key], after[key]
    spec = new["spec"]
    pod = spec["template"]["spec"]
    replicas = spec.get("replicas", 1)
    if spec.get("strategy", {}).get("type") == "Recreate" or any(
            "persistentVolumeClaim" in v for v in pod.get("volumes") or []):
        return Assessment("complex", "The Deployment uses Recreate or mounts persistent storage.")
    if not 1 <= replicas <= MAX_SIMPLE_REPLICAS or len(pod["containers"]) != 1:
        return Assessment("complex", "The rollout exceeds the one-container, one-to-three replica limit.")

    paths = set(diff_paths(old, new))
    prev = old["spec"]["template"]["spec"]["containers"][0]
    cur = pod["containers"][0]
    if paths == {CONTAINER + "image"}:
        old_image, new_image = prev["image"], cur["image"]
        repo, _, tag = new_image.rpartition(":")
        if not repo or "@" in new_image or not tag or "/" in tag or tag == "latest" or repo != old_image.rpartition(":")[0]:
            return Assessment("moderate", "Only a tag change within the same image repository is eligible.")
        family, expected, what = "image", {"ImagePullBackOff", "ErrImagePull"}, "image tag"
    elif len(paths) == 1 and paths <= PROBES:
        family, expected, what = "probe", {"ProbeFailing"}, "HTTP probe path"
    elif LIMIT in paths and paths <= {LIMIT, REQUEST}:
        try:
            if parse_quantity(cur["resources"]["limits"]["memory"]) <= parse_quantity(prev["resources"]["limits"]["memory"]):
                return Assessment("moderate", "The memory limit does not increase after an OOM.")
        except (KeyError, ValueError):
            return Assessment("moderate", "The memory limit change could not be verified.")
        family, expected, what = "resources", {"OOMKilled"}, "memory settings"
    else:
        return Assessment("moderate", "The edited fields are outside the automatic rollback rules.")

    if family != incident.get("fix_class") or not expected.intersection(incident.get("observed", set())):
        return Assessment("moderate", f"The diagnosis or Kubernetes signals do not corroborate the {what} change.")
    return Assessment("simple", f"One Deployment. Kubernetes signals match the {what} change.")


def manifest_assessment(scope: Assessment | None, files: int, mixed: bool, retry: bool, restored: bool) -> Assessment:
    if mixed:
        return Assessment("complex", "This plan combines a Git change and a live cluster action.")
    if files != 1:
        return Assessment("complex", "This plan changes multiple files.")
    if scope is None:
        return Assessment("complex", "The rendered impact is unknown.")
    if scope.level != "simple":
        return scope
    if retry:
        return Assessment("moderate", "A previous attempt needed correction.")
    if not restored:
        return Assessment("moderate", "Git could not confirm an exact rollback of the latest recent change to this file.")
    return Assessment("simple", scope.reason + " Git confirms an exact rollback.")


def describe_assessment(fix: dict) -> str:
    assessment = fix.get("assessment") or {}
    return f"{assessment['level'].capitalize()} · {assessment['reason']}" if assessment else "Unclassified"


def describe_scores(diagnosis: dict, fix: dict) -> str:
    def score(value):
        value = confidence(value)
        return f"{value:g}" if value is not None else "unknown"
    return f"Diagnosis {score(diagnosis.get('confidence'))} · Fix {score(fix.get('confidence'))}"
