"""Deterministic fix allowlist: compare old vs new manifests field by field and reject
any change outside the allowed fix classes. The LLM proposes; this decides."""

from __future__ import annotations

import posixpath
import re

import yaml

ALLOWED_PATHS = {
    ("Deployment", "StatefulSet"): [
        r"spec\.replicas",
        r"spec\.template\.spec\.containers\[\*\]\.resources(\..*)?",
        r"spec\.template\.spec\.containers\[\*\]\.image",
        r"spec\.template\.spec\.containers\[\*\]\.(env|envFrom)(\[\*\])?(\..*)?",
        r"spec\.template\.spec\.containers\[\*\]\.(livenessProbe|readinessProbe|startupProbe)(\..*)?",
    ],
    ("Service",): [r"spec\.selector(\..*)?", r"spec\.ports\[\*\]\.targetPort"],
    ("ConfigMap",): [r"data(\..*)?"],
    ("NetworkPolicy",): [r"spec(\..*)?", r"metadata\.labels(\..*)?"],
    ("PersistentVolumeClaim",): [r"spec\.resources\.requests\.storage"],
    ("Kustomization",): [r"resources(\[\*\])?"],
}
CREATABLE_KINDS = {"NetworkPolicy"}
DELETABLE_KINDS = {"NetworkPolicy"}

_UNITS = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "K": 10**3, "M": 10**6, "G": 10**9, "T": 10**12}


def parse_quantity(q) -> float:
    m = re.fullmatch(r"([0-9.]+)([A-Za-z]*)", str(q).strip())
    if not m:
        raise ValueError(f"bad quantity {q!r}")
    num, unit = float(m.group(1)), m.group(2)
    if unit == "m":
        return num / 1000
    return num * _UNITS.get(unit, 1)


def _docs(text: str) -> dict[tuple[str, str], dict]:
    out = {}
    for d in yaml.safe_load_all(text):
        if isinstance(d, dict):
            kind = d.get("kind") or ("Kustomization" if "resources" in d or "configMapGenerator" in d else "?")
            name = (d.get("metadata") or {}).get("name", "")
            out[(kind, name)] = d
    return out


def diff_paths(a, b, prefix: str = "") -> list[str]:
    """Leaf paths that differ, with list indexes normalised to [*]."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in set(a) | set(b):
            p = f"{prefix}.{k}" if prefix else str(k)
            if k not in a or k not in b:
                out.append(p)
            else:
                out += diff_paths(a[k], b[k], p)
        return out
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return [f"{prefix}[*]"]
        out = []
        for x, y in zip(a, b):
            out += diff_paths(x, y, f"{prefix}[*]")
        return out
    return [] if a == b else [prefix]


def _allowed(kind: str, path: str) -> bool:
    for kinds, patterns in ALLOWED_PATHS.items():
        if kind in kinds and any(re.fullmatch(p, path) for p in patterns):
            return True
    return False


PROBES = ("livenessProbe", "readinessProbe", "startupProbe")


def _containers(doc: dict) -> dict[str, dict]:
    spec = ((doc.get("spec") or {}).get("template") or {}).get("spec") or {}
    return {c.get("name", ""): c for c in spec.get("containers") or [] if isinstance(c, dict)}


def removed_probes(old: dict, new: dict) -> list[str]:
    """A fix may repair a probe but never delete one: removing a health check hides the symptom
    instead of fixing it (the model once proposed exactly that for a healthy pod)."""
    out = []
    new_c = _containers(new)
    for name, c in _containers(old).items():
        for probe in PROBES:
            if c.get(probe) and not (new_c.get(name) or {}).get(probe):
                out.append(f"removes the {probe} of container '{name}': probes may be fixed, not removed")
    return out


def probe_commands(old: dict, new: dict) -> list[str]:
    """A fix may repair a probe's path, port or timing, never make it run a command: `exec` is arbitrary
    code in the container, and like a changed `command` it would run in the sandbox (check 7) before a
    person has seen it. An existing exec probe may stay as it is or be replaced by another kind."""
    out = []
    before = _containers(old)
    for name, c in _containers(new).items():
        for probe in PROBES:
            now = (c.get(probe) or {}).get("exec") if isinstance(c.get(probe), dict) else None
            was = ((before.get(name) or {}).get(probe) or {}).get("exec")
            if now is not None and now != was:
                out.append(f"sets a command in the {probe} of container '{name}': a fix may not make a probe run a command")
    return out


def duplicates(text: str) -> list[str]:
    """Objects a file defines more than once. Only the last copy would be compared with the old file, so an
    earlier one could carry any change past this check."""
    seen, out = set(), []
    for d in yaml.safe_load_all(text):
        if not isinstance(d, dict):
            continue
        key = (d.get("kind") or "?", (d.get("metadata") or {}).get("name", ""))
        if key in seen and f"{key[0]}/{key[1]}" not in out:
            out.append(f"{key[0]}/{key[1]}")
        seen.add(key)
    return out


def image_repository(image) -> str:
    """'registry:5000/team/app:1.2@sha256:...' -> 'registry:5000/team/app'."""
    name = str(image or "").split("@", 1)[0]
    head, slash, last = name.rpartition("/")
    return head + slash + last.split(":", 1)[0]


def changed_image_sources(old: dict, new: dict) -> list[str]:
    """A fix may move an image to another tag, never to another registry or repository. The model reads
    logs, so a poisoned log line could name an attacker's image, and the sandbox (check 7) runs the fix
    before a person has seen it."""
    out = []
    before = _containers(old)
    for name, c in _containers(new).items():
        was, now = (before.get(name) or {}).get("image"), c.get("image")
        if was != now and image_repository(was) != image_repository(now):
            out.append(f"changes the image of container '{name}' from {was} to {now}: only the tag may change, "
                       "not the registry or repository")
    return out


SAFE_PATH = re.compile(r"^[A-Za-z0-9_.\-/]+$")
LOCAL_FILE = re.compile(r"^[A-Za-z0-9_.\-]+\.ya?ml$")  # a file next to the kustomization, nothing else


def path_problem(path: str) -> str | None:
    """A fix path must be a plain relative path inside the repo: no '..', no absolute path, no tricks.
    The model writes these, so they are checked before anything touches the disk."""
    if not isinstance(path, str) or not path or not SAFE_PATH.match(path):
        return f"{path!r}: invalid path"
    if path.startswith("/") or posixpath.normpath(path) != path or ".." in path.split("/"):
        return f"{path}: path must be relative and normalised (no '..')"
    return None


def kustomization_problems(path: str, old: str | None, new: str, new_files: dict[str, str]) -> list[str]:
    """A kustomization in network/ may only list local NetworkPolicy files: ones it listed before, or
    ones this fix creates next to it. No remote URLs, other directories or generators."""
    try:
        new_doc = yaml.safe_load(new) or {}
        old_doc = (yaml.safe_load(old) or {}) if old else {}
    except yaml.YAMLError as e:
        return [f"{path}: invalid YAML: {e}"]
    before = set(old_doc.get("resources") or [])
    here = posixpath.dirname(path)
    out = []
    for entry in new_doc.get("resources") or []:
        if entry in before:
            continue
        if not isinstance(entry, str) or not LOCAL_FILE.match(entry):
            out.append(f"{path}: resource {entry!r} is not allowed; only local .yaml files in {here}/ may be added")
        elif f"{here}/{entry}" not in new_files:
            out.append(f"{path}: resource {entry!r} must be a file created by this fix")
    return out


def check_fix(old_files: dict[str, str | None], new_files: dict[str, str], apps_path: str = "apps") -> list[str]:
    """Return a list of violations (empty = allowed)."""
    problems: list[str] = []
    for path, new in new_files.items():
        old = old_files.get(path)
        if bad := path_problem(path):
            problems.append(bad)
            continue
        if not path.startswith(apps_path + "/"):
            problems.append(f"{path}: only files under {apps_path}/ may change")
            continue
        if path.endswith(".env"):
            if old is None:
                problems.append(f"{path}: new .env files are not allowed")
            continue  # config values: allowed (fix_class config)
        if not path.endswith((".yaml", ".yml")):
            problems.append(f"{path}: unsupported file type")
            continue
        try:
            new_docs = _docs(new)
            old_docs = _docs(old) if old is not None else {}
            twice = duplicates(new)
        except yaml.YAMLError as e:
            problems.append(f"{path}: invalid YAML: {e}")
            continue
        if twice:
            problems.append(f"{path}: defines {', '.join(twice)} more than once")
            continue
        if path.endswith("kustomization.yaml") and not path.startswith(f"{apps_path}/network/"):
            problems.append(f"{path}: kustomization changes are only allowed in {apps_path}/network/")
            continue
        if path.endswith("kustomization.yaml"):
            if more := kustomization_problems(path, old, new, new_files):
                problems += more
                continue
        for key, doc in new_docs.items():
            kind = key[0]
            if key not in old_docs:
                if kind not in CREATABLE_KINDS:
                    problems.append(f"{path}: creating {kind}/{key[1]} is not allowed")
                continue
            for p in diff_paths(old_docs[key], doc):
                if not _allowed(kind, p):
                    problems.append(f"{path}: change to {kind}/{key[1]} field '{p}' is outside the fix allowlist")
            if kind in ("Deployment", "StatefulSet"):
                problems += [f"{path}: {kind}/{key[1]} {m}" for m in
                             removed_probes(old_docs[key], doc) + probe_commands(old_docs[key], doc)
                             + changed_image_sources(old_docs[key], doc)]
            if kind == "PersistentVolumeClaim":
                try:
                    o = parse_quantity(old_docs[key]["spec"]["resources"]["requests"]["storage"])
                    n = parse_quantity(doc["spec"]["resources"]["requests"]["storage"])
                    if n > 2 * o:
                        problems.append(f"{path}: PVC growth limited to 2x ({o / 2**30:.1f}Gi -> {n / 2**30:.1f}Gi)")
                    if n < o:
                        problems.append(f"{path}: PVCs cannot shrink")
                except (KeyError, TypeError, ValueError) as e:
                    problems.append(f"{path}: could not read PVC size: {e}")
        for key in old_docs:
            if key not in new_docs and key[0] not in DELETABLE_KINDS:
                problems.append(f"{path}: deleting {key[0]}/{key[1]} is not allowed")
    return problems


def rendered_problems(old_render: str, new_render: str) -> list[str]:
    """Second line of defence, on what kustomize actually produces: a fix may create or delete only
    NetworkPolicies (and a ConfigMap whose generated name changed with its content)."""
    def index(text):
        return {(d.get("kind"), (d.get("metadata") or {}).get("name")) for d in yaml.safe_load_all(text) if isinstance(d, dict)}
    old, new = index(old_render), index(new_render)
    out = []
    for kind, name in sorted(new - old, key=str):
        if kind not in CREATABLE_KINDS and kind != "ConfigMap":
            out.append(f"the fix would create {kind}/{name}; only NetworkPolicies may be added")
    for kind, name in sorted(old - new, key=str):
        if kind not in DELETABLE_KINDS and kind != "ConfigMap":
            out.append(f"the fix would delete {kind}/{name}")
    created_cm = [k for k in new - old if k[0] == "ConfigMap"]
    removed_cm = [k for k in old - new if k[0] == "ConfigMap"]
    if len(created_cm) > len(removed_cm):
        out.append("the fix would create a new ConfigMap that replaces none")
    return out
