"""Immunity: test developers' pull requests before they are merged (PREMERGE=true).

The sandbox that proves Devon's own fixes (agent/simulate.py) also answers the opposite question: would
this pull request break something that works now? For every open PR on the gitops repo Devon deploys two
copies side by side, main as it is and main with the PR merged in, and watches every Deployment in both:

  safe     every workload rolls out and stays healthy with the PR
  breaks   a workload fails with the PR and not without it
  unknown  nothing was proven (sandbox unavailable, main is broken too, the PR may not be run)

The verdict goes on the PR as a commit status and a comment. When a finished incident had the same symptom
on the same workload from the same kind of change, the comment names it. No model call is involved, and
Devon never merges, closes or edits a developer's PR.

Safety: a PR runs here before anyone has reviewed it, so preflight() refuses forks, symlinks, remote
kustomize resources and images from a repository main doesn't already use, and the sandbox namespaces
enforce the "baseline" Pod Security Standard (no privileged pods, host paths or host network). Everything
else runs as devon-sim, confined by the policy in infra/rbac/sim.yaml.
"""

from __future__ import annotations

import asyncio
import io
import logging
import posixpath
import re
import secrets
import tarfile
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from agent.gate.allowlist import diff_paths, image_repository
from agent.gate.validate import _index, _run
from agent.simulate import HARD_SYMPTOMS, PREFIX, SimulationUnavailable, rewrite, sandbox_objects

log = logging.getLogger("devon.premerge")

CONTEXT = "devon/pre-merge"
SAFE, BREAKS, UNKNOWN = "safe", "breaks", "unknown"
GITHUB_STATE = {SAFE: "success", BREAKS: "failure", UNKNOWN: "error"}
HARD_SIGHTINGS = 3   # polls a hard symptom must be seen in before it counts
RETRY_S = 300        # try an "unknown" verdict again after this long
POD_SECURITY = {"pod-security.kubernetes.io/enforce": "baseline"}
FIELD_CLASS = [("resources", "resources"), ("image", "image"), ("livenessProbe", "probe"), ("readinessProbe", "probe"),
               ("startupProbe", "probe"), ("env", "config"), ("envFrom", "config")]


@dataclass
class Verdict:
    state: str
    detail: str
    workload: str = ""
    symptoms: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    seconds: float = 0.0


# The kustomization fields Devon renders for an unreviewed PR. Matched exactly, because kustomize also accepts
# "Resources" for "resources", and an unknown spelling would slip past the checks below.
KUSTOMIZE_FIELDS = {"apiVersion", "kind", "metadata", "namespace", "namePrefix", "nameSuffix", "labels", "commonLabels",
                    "commonAnnotations", "resources", "bases", "components", "crds", "images", "replicas", "patches",
                    "patchesStrategicMerge", "patchesJson6902", "configMapGenerator", "secretGenerator", "generatorOptions",
                    "replacements", "sortOptions"}


# --- what may run ---------------------------------------------------------------------

def _pod(doc: dict) -> dict:
    spec = doc.get("spec") or {}
    if doc.get("kind") == "CronJob":
        spec = (spec.get("jobTemplate") or {}).get("spec") or {}
    return ((spec.get("template") or {}).get("spec") or {}) if isinstance(spec, dict) else {}


def _pod_images(doc: dict) -> set[str]:
    return {str(c.get("image") or "") for key in ("containers", "initContainers") for c in _pod(doc).get(key) or []}


def unsafe_pods(after: dict) -> list[str]:
    """Pods with access to the node. The sandbox namespace refuses them too; this gives a clear reason."""
    out = []
    for (kind, name, _), doc in after.items():
        pod = _pod(doc)
        if any(pod.get(k) for k in ("hostNetwork", "hostPID", "hostIPC")) or any(
                "hostPath" in v for v in pod.get("volumes") or []):
            out.append(f"{kind}/{name} uses the node's network, processes or files")
        for c in (pod.get("containers") or []) + (pod.get("initContainers") or []):
            sc = c.get("securityContext") or {}
            if sc.get("privileged") or (sc.get("capabilities") or {}).get("add"):
                out.append(f"{kind}/{name} asks for extra privileges")
    return out


def new_image_sources(before: dict, after: dict) -> list[str]:
    """Images from a repository that main doesn't use yet."""
    known = {image_repository(i) for d in before.values() for i in _pod_images(d)}
    return sorted(i for i in {i for d in after.values() for i in _pod_images(d)} if image_repository(i) not in known)


def web_addresses(value, key: str = "") -> list[str]:
    """http(s) addresses anywhere in a kustomization. kustomize downloads them from every field that takes a file
    (patches, generators, ...), on this machine, so a PR could read internal addresses. Only `literals` are plain text."""
    if isinstance(value, dict):
        return [u for k, v in value.items() for u in web_addresses(v, str(k))]
    if isinstance(value, list):
        return [u for v in value for u in web_addresses(v, key)]
    return [str(value)] if key != "literals" and re.search(r"https?:", str(value), re.I) else []


def tree_problems(root: Path, apps_path: str) -> list[str]:
    """Things kustomize would follow out of the repository: symlinks and remote or outside resources."""
    out = [f"{p.relative_to(root)} is a symlink" for p in root.rglob("*") if p.is_symlink()]
    for k in (root / apps_path).rglob("*"):
        if k.is_symlink() or k.name not in ("kustomization.yaml", "kustomization.yml", "Kustomization"):
            continue
        try:
            doc = yaml.safe_load(k.read_text()) or {}
        except (yaml.YAMLError, UnicodeDecodeError):
            out.append(f"{k.relative_to(root)} is not valid YAML")
            continue
        if not isinstance(doc, dict):
            out.append(f"{k.relative_to(root)} is not a kustomization")
            continue
        for key in ("resources", "bases", "components", "crds"):
            for entry in doc.get(key) or []:
                target = Path(posixpath.normpath(k.parent / str(entry)))
                if not target.is_relative_to(root) or not target.exists():
                    out.append(f"{k.relative_to(root)} refers to {str(entry)[:80]!r}, which is not in the repository")
        for key in doc:
            if key not in KUSTOMIZE_FIELDS:
                out.append(f"{k.relative_to(root)} uses {str(key)[:80]}, which Devon does not run")
        for url in web_addresses(doc):
            out.append(f"{k.relative_to(root)} refers to {url[:80]!r}, which is not in the repository")
    return out


# --- incident memory --------------------------------------------------------------------

def change_classes(before: dict, after: dict) -> set[str]:
    """What kind of change this is, in the fix classes incidents are filed under."""
    out = set()
    for key in before.keys() | after.keys():
        old, new = before.get(key), after.get(key)
        if old == new:
            continue
        kind = key[0]
        if kind == "NetworkPolicy":
            out.add("networkpolicy")
        elif kind == "ConfigMap":
            out.add("config")
        elif kind == "PersistentVolumeClaim":
            out.add("pvc_size")
        elif old and new:
            for path in diff_paths(old, new):
                if kind == "Service" and path.startswith("spec.selector"):
                    out.add("selector")
                elif path == "spec.replicas":
                    out.add("replicas")
                for name, cls in FIELD_CLASS:
                    if re.search(rf"containers\[\*\]\.{name}\b", path):
                        out.add(cls)
    return out


def matching_incident(store, namespace: str, workload: str, symptoms: set[str], classes: set[str]) -> dict | None:
    """The latest fixed incident with the same workload, a shared symptom and the same kind of change."""
    for inc in store.list(200):
        if inc["state"] != "RESOLVED" or inc["workload"] != workload or inc["namespace"] != namespace:
            continue
        if (inc.get("diagnosis") or {}).get("fix_class") not in classes:
            continue
        if symptoms & {s["symptom"] for s in store.signals(inc["id"])}:
            return inc
    return None


# --- deciding -----------------------------------------------------------------------------

class PrJudge:
    """Would the PR break a workload that is healthy without it? Free of I/O so it can be tested.

    `observe` gets, per workload, the problems [(symptom, summary)] and whether the rollout finished
    (None if it isn't a Deployment), for the main copy and the PR copy at the same moment. A hard symptom
    decides at once. A soft one (not ready, probe failing) is normal while a copy starts, so it counts only
    if it is still there at the end. A problem that main has too is never blamed on the PR."""

    def __init__(self, workloads: list[str], healthy_s: float, start: float):
        self.workloads, self.healthy_s, self.start = workloads, healthy_s, start
        self.sightings: dict[tuple[str, str], int] = {}
        self.main_seen: set[tuple[str, str]] = set()
        self.last_main: dict[str, tuple[list, bool | None]] = {}
        self.last_pr: dict[str, tuple[list, bool | None]] = {}
        self.clean_since: float | None = None

    def observe(self, main: dict, pr: dict, now: float) -> None:
        self.last_main, self.last_pr = main, pr
        for wl, (found, _) in main.items():
            self.main_seen |= {(wl, sym) for sym, _ in found if sym in HARD_SYMPTOMS}
        for wl, (found, _) in pr.items():
            for sym in {s for s, _ in found if s in HARD_SYMPTOMS}:
                self.sightings[wl, sym] = self.sightings.get((wl, sym), 0) + 1
        clean = all(not found and rolled is not False for found, rolled in pr.values())
        self.clean_since = (self.clean_since or now) if clean else None

    def _breaks(self, wl: str, symptoms: list[str]) -> Verdict:
        lines = [m for s, m in self.last_pr.get(wl, ([], None))[0] if s in symptoms]
        return Verdict(BREAKS, f"{wl}: {', '.join(symptoms)}", wl, symptoms, lines[:3])

    def early(self, now: float) -> Verdict | None:
        for wl in self.workloads:
            hard = sorted(s for (w, s), n in self.sightings.items()
                          if w == wl and n >= HARD_SIGHTINGS and (w, s) not in self.main_seen)
            if hard:
                return self._breaks(wl, hard)
        if self.clean_since is not None and now - self.clean_since >= self.healthy_s:
            return Verdict(SAFE, f"all {len(self.workloads)} workloads stayed healthy for {int(now - self.clean_since)}s")
        return None

    def final(self, now: float) -> Verdict:
        if v := self.early(now):
            return v
        shared = []
        for wl in self.workloads:
            (m_found, m_rolled), (p_found, p_rolled) = self.last_main.get(wl, ([], None)), self.last_pr.get(wl, ([], None))
            if not p_found and p_rolled is not False:
                continue
            if m_found or m_rolled is False:
                shared.append(wl)
                continue
            return self._breaks(wl, sorted({s for s, _ in p_found}) or ["RolloutStuck"])
        if shared:
            return Verdict(UNKNOWN, f"{', '.join(shared)} did not become healthy without the PR either, so it proves nothing")
        return Verdict(UNKNOWN, "the workloads were not healthy for long enough before time ran out")


async def compare(sim, number: int, main_render: str, pr_render: str) -> Verdict:
    """Run main and main+PR side by side in two throwaway namespaces."""
    started, tag = time.time(), secrets.token_hex(2)
    ns_main, ns_pr = f"{PREFIX}pr{number}-{tag}-main", f"{PREFIX}pr{number}-{tag}-new"
    try:
        await sim.check_guard()
        main_docs, _ = rewrite(main_render, ns_main)
        pr_docs, _ = rewrite(pr_render, ns_pr)
        workloads = sorted({d["metadata"]["name"] for d in pr_docs if d["kind"] == "Deployment"})
        if not workloads:
            return Verdict(UNKNOWN, "the PR leaves no Deployment to test")
        namespaces = sandbox_objects(ns_main, 0) + sandbox_objects(ns_pr, 0)
        for d in namespaces:
            if d["kind"] == "Namespace":
                d["metadata"]["labels"] |= POD_SECURITY
        await sim._apply(namespaces)
        await sim._apply(main_docs)
        await sim._apply(pr_docs)
        judge = PrJudge(workloads, sim.healthy_s, time.time())

        def look(ns: str) -> dict:
            return {wl: sim._observe(ns, wl, judge.start) for wl in workloads}
        while True:
            await asyncio.sleep(sim.poll_s)
            main, pr = await asyncio.gather(asyncio.to_thread(look, ns_main), asyncio.to_thread(look, ns_pr))
            now = time.time()
            judge.observe(main, pr, now)
            verdict = judge.early(now)
            if verdict is None and now - judge.start >= sim.window_s:
                verdict = judge.final(now)
            if verdict:
                verdict.seconds = now - started
                return verdict
    except SimulationUnavailable as e:
        return Verdict(UNKNOWN, str(e)[:400], seconds=time.time() - started)
    finally:
        await sim._delete(ns_main, ns_pr)


# --- reporting ------------------------------------------------------------------------------

def _code(text: str) -> str:
    """Cluster text in a PR comment: one inert line, no markdown and no @mentions."""
    return "`" + re.sub(r"[`\r\n]+", " ", str(text))[:240].strip() + "`"


def status_text(v: Verdict, inc: dict | None) -> str:
    if v.state == BREAKS:
        text = f"Would break {v.workload}: {', '.join(v.symptoms)}" + (f". Same failure as incident #{inc['id']}" if inc else "")
    else:
        text = ("Safe: " if v.state == SAFE else "Not proven: ") + v.detail
    return text[:140]


def comment_text(name: str, v: Verdict, sha: str, inc: dict | None) -> str:
    foot = (f"\n\n<sub>{name} ran `main` and `main` + this PR (`{sha[:8]}`) side by side in throwaway namespaces "
            f"({int(v.seconds)}s, no AI model call). Real traffic, stored data and node pressure are not simulated.</sub>")
    if v.state == SAFE:
        return f"### ✅ No breakage found\n\n{v.detail[:1].upper() + v.detail[1:]} with this change.{foot}"
    if v.state == UNKNOWN:
        return f"### ⚠️ Devon could not test this change\n\n{_code(v.detail)}\n\nReview it as usual.{foot}"
    body = [f"### ❌ This change would break `{v.workload}`", "",
            f"With this PR `{v.workload}` fails with **{', '.join(v.symptoms)}**. Without it, it is healthy.", ""]
    body += [f"- {_code(line)}" for line in v.evidence]
    if inc:
        d, fix = inc.get("diagnosis") or {}, inc.get("fix") or {}
        body += ["", f"**This has happened before: incident #{inc['id']}.**"]
        if d.get("root_cause"):
            body.append(f"- Root cause then: {_code(d['root_cause'])}")
        if fix.get("title"):
            body.append(f"- Fix then: {_code(fix['title'])}" + (f" ({inc['pr_url']})" if inc.get("pr_url") else ""))
    return "\n".join(body) + foot


# --- the loop ---------------------------------------------------------------------------------

class PreMerge:
    def __init__(self, s, store, repo, githost, simulator, notifier):
        self.s, self.store, self.repo, self.githost = s, store, repo, githost
        self.sim, self.notifier = simulator, notifier
        self._waiting: set[tuple[int, str]] = set()

    async def _status(self, sha: str, state: str, text: str, url: str = "") -> bool:
        try:
            await self.githost.set_status(sha, state, text, CONTEXT, url)
            return True
        except Exception as e:  # usually a token without "Commit statuses: write"; the comment still goes out
            log.warning("could not set the commit status on %s: %s", sha[:8], e)
            return False

    async def tick(self) -> None:
        prs = await self.githost.list_prs()
        own = {i["pr_number"] for i in self.store.list(200) if i.get("pr_number")}
        for pr in prs:
            if pr["number"] in own or pr.get("draft"):
                continue  # Devon's fixes go through its own gate
            last = self.store.premerge_last(pr["number"])
            if last and last["head_sha"] == pr["head_sha"] and last["state"] == UNKNOWN \
                    and time.time() - last["ts"] < RETRY_S:
                continue
            decided = last and last["head_sha"] == pr["head_sha"] and last["state"] != UNKNOWN
            busy = self.store.open_incidents()
            if busy and decided:
                continue  # keep the verdict on the PR; it is checked again once main is quiet
            if busy:  # a live incident comes first: it needs the sandbox, and main is broken meanwhile
                if (pr["number"], pr["head_sha"]) not in self._waiting:
                    self._waiting.add((pr["number"], pr["head_sha"]))
                    await self._status(pr["head_sha"], "pending", f"Waiting for incident #{busy[0]['id']} to finish")
                continue
            try:
                await self.check(pr, last)
            except Exception as e:
                log.exception("pre-merge check of PR #%d failed", pr["number"])
                await self._report(pr, "", Verdict(UNKNOWN, f"{type(e).__name__}: {str(e)[:200]}"), None, last)

    async def check(self, pr: dict, last: dict | None) -> None:
        sha = pr["head_sha"]
        if pr["fork"]:
            key = "fork"
            if not (last and last["head_sha"] == sha):
                await self._report(pr, key, Verdict(UNKNOWN, "Devon does not run pull requests from forks"), None, last)
            return
        apps = self.s.gitops_apps_path
        with tempfile.TemporaryDirectory(prefix="devon-pr-") as tmp:
            main_dir, pr_dir = Path(tmp) / "main", Path(tmp) / "pr"
            merged = await self.repo.export_merge(pr["number"], sha, apps, main_dir, pr_dir)
            # The verdict holds for this head on these manifests; main moving elsewhere (a postmortem) is no news.
            key = f"{merged['main']}:{merged['pr']}"
            if last and last["head_sha"] == sha and last["tree"] == key and last["state"] != UNKNOWN:
                return
            if merged["conflict"]:
                verdict, inc = Verdict(UNKNOWN, "the PR conflicts with main"), None
            elif merged["main"] == merged["pr"]:
                verdict, inc = Verdict(SAFE, f"nothing under {apps}/ changes"), None
            else:
                verdict, inc = await self._run(pr, main_dir, pr_dir)
        await self._report(pr, key, verdict, inc, last)

    async def _run(self, pr: dict, main_dir: Path, pr_dir: Path) -> tuple[Verdict, dict | None]:
        apps = self.s.gitops_apps_path
        if problems := tree_problems(pr_dir, apps):
            return Verdict(UNKNOWN, "not run: " + "; ".join(problems[:3])), None
        rc_main, main_render = await _run("kubectl", "kustomize", str(main_dir / apps))
        rc_pr, pr_render = await _run("kubectl", "kustomize", str(pr_dir / apps))
        if rc_main != 0:
            return Verdict(UNKNOWN, "the manifests on main do not render"), None
        if rc_pr != 0:
            return Verdict(BREAKS, "the manifests do not render", "the build", ["KustomizeError"],
                           [pr_render.strip().replace(str(pr_dir), "")[-240:]]), None
        before, after = _index(main_render), _index(pr_render)
        if images := new_image_sources(before, after):
            return Verdict(UNKNOWN, f"not run: image from a new source, a person must review it: {', '.join(images[:3])}"), None
        if unsafe := unsafe_pods(after):
            return Verdict(UNKNOWN, f"not run, a person must review it: {'; '.join(unsafe[:3])}"), None
        await self._status(pr["head_sha"], "pending", "Running main and this PR side by side in a sandbox")
        verdict = await compare(self.sim, pr["number"], main_render, pr_render)
        inc, classes = None, change_classes(before, after)
        if verdict.state == BREAKS and set(verdict.symptoms) <= {"FailedScheduling", "Pending"} \
                and not classes & {"resources", "replicas"}:
            # The PR asks for nothing more than main does, so it was the cluster that had no room for a second copy.
            return Verdict(UNKNOWN, "the cluster has no room for the sandbox", seconds=verdict.seconds), None
        if verdict.state == BREAKS:
            inc = matching_incident(self.store, self.s.watch_namespaces[0], verdict.workload, set(verdict.symptoms), classes)
        return verdict, inc

    async def _report(self, pr: dict, key: str, v: Verdict, inc: dict | None, last: dict | None) -> None:
        number, sha = pr["number"], pr["head_sha"]
        self._waiting.discard((number, sha))
        repeat = last and last["head_sha"] == sha and last["state"] == v.state
        # Recorded first: if GitHub is down, the scoreboard still shows the result.
        self.store.premerge_add(number, sha, key, v.state, v.detail, v.workload, v.symptoms, inc["id"] if inc else None,
                                pr["title"], pr["url"], pr["author"], v.seconds)
        url = ""
        if not repeat:
            try:
                url = await self.githost.comment(number, comment_text(self.s.name, v, sha, inc)) or ""
            except Exception as e:
                log.warning("could not comment on PR #%d: %s", number, e)
        await self._status(sha, GITHUB_STATE[v.state], status_text(v, inc), url)
        log.info("PR #%d (%s): %s: %s", number, sha[:8], v.state, v.detail)
        if v.state == BREAKS and not repeat:
            await self.notifier.announce(f"🛡 [{self.s.name}] PR #{number} would break {v.workload} "
                                         f"({', '.join(v.symptoms)}). Warned before merge: {pr['url']}")


async def run_premerge(pm: PreMerge, interval: int) -> None:
    while True:
        try:
            await pm.tick()
        except Exception as e:
            log.warning("pre-merge check failed: %s", e)
        await asyncio.sleep(interval)


def extract(data: bytes, dest: Path) -> None:
    """Unpack `git archive` output. The "data" filter refuses paths and links that leave `dest`."""
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(dest, filter="data")
