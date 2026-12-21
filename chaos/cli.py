"""Chaos harness: inject faults as ordinary-looking git commits to the gitops repo.

  devon-chaos list
  devon-chaos inject oom-limit
  devon-chaos inject wedge       # runtime fault (no commit): wedges one api pod
  devon-chaos inject port-rename # harder: cause in one file, symptom on another workload, fix in a third
  devon-chaos barrage            # one fault per workload, at once
  devon-chaos reset              # restore apps/ to the `baseline` tag (new commit, history kept)
  devon-chaos propose memory-100    # open a developer's PR (not merged), for the pre-merge check
  devon-chaos status
  devon-chaos add-shop           # add the second namespace (shop/) to the gitops repo, for devon-shop
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field

from agent.config import ROOT, get_settings
from agent.githost.github import GitHubHost
from agent.gitrepo import GitRepo

NETPOL = """apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: redis-ingress
spec:
  podSelector:
    matchLabels: { app: redis }
  policyTypes: [Ingress]
  ingress:
    - from:
        - podSelector:
            matchLabels: { app: frontend }
      ports:
        - { port: 6379, protocol: TCP }
"""


@dataclass
class Fault:
    workload: str
    message: str           # looks like a normal change; the agent must not be told it's a fault
    edits: list[tuple[str, str, str]] = field(default_factory=list)   # (path, old, new)
    create: dict[str, str] = field(default_factory=dict)
    expected: str = ""      # expected diagnosis -> fix, for humans and scenario tests
    fix_class: str = ""
    needs: str = ""         # precondition note; fault refuses to run unless --force
    app: str = "demo"       # ArgoCD application (= namespace) the fault lands in
    runtime: bool = False   # not a commit: done to a live pod (nothing in git changed)


FAULTS: dict[str, Fault] = {
    "oom-limit": Fault("api", "api: tighten memory to free node capacity",
                       [("apps/api/deployment.yaml",
                         "requests: { cpu: 50m, memory: 128Mi }\n            limits: { memory: 512Mi }",
                         "requests: { cpu: 50m, memory: 64Mi }\n            limits: { memory: 96Mi }")],
                       expected="limit below usage (~120Mi) -> restore 128Mi/512Mi", fix_class="resources"),
    "bad-image": Fault("api", "api: bump image to 1.0.10",
                       [("apps/api/deployment.yaml", "image: devon-demo:1.0.0", "image: devon-demo:1.0.10")],
                       expected="tag does not exist -> back to 1.0.0", fix_class="image"),
    "config-key": Fault("api", "api: rename redis setting for the new client library",
                        [("apps/api/config.env", "REDIS_URL=", "REDIS_URI=")],
                        expected="REDIS_URL missing -> restore key", fix_class="config"),
    "broken-probe": Fault("api", "api: point liveness at /health",
                          [("apps/api/deployment.yaml", "livenessProbe:\n            httpGet: { path: /healthz",
                            "livenessProbe:\n            httpGet: { path: /health")],
                          expected="liveness 404 -> /healthz", fix_class="probe"),
    "selector": Fault("api", "api: move service selector to api-v2 ahead of migration",
                      [("apps/api/service.yaml", "selector: { app: api }", "selector: { app: api-v2 }")],
                      expected="selector matches no pods -> app: api", fix_class="selector"),
    "netpol": Fault("api", "network: restrict redis ingress",
                    [("apps/network/kustomization.yaml", "resources: []", "resources: [redis-ingress.yaml]")],
                    create={"apps/network/redis-ingress.yaml": NETPOL},
                    expected="policy blocks api -> allow app: api", fix_class="networkpolicy"),
    "unschedulable": Fault("api", "api: raise cpu request for peak traffic",
                           [("apps/api/deployment.yaml", "requests: { cpu: 50m, memory: 128Mi }",
                             'requests: { cpu: "64", memory: 128Mi }')],
                           expected="64 CPUs requested -> restore 50m", fix_class="resources"),
    "app-bug": Fault("api", "release api 1.1.0",
                     [("apps/api/deployment.yaml", "image: devon-demo:1.0.0", "image: devon-demo:1.1.0")],
                     expected="code bug in 1.1.0 -> escalate, suggest rollback", fix_class="none"),
    "frontend-bad-image": Fault("frontend", "frontend: bump image to 1.0.1",
                                [("apps/frontend/deployment.yaml", "image: devon-demo:1.0.0", "image: devon-demo:1.0.1")],
                                expected="tag does not exist -> back to 1.0.0", fix_class="image"),
    "redis-bad-image": Fault("redis", "redis: patch release 7.2.00",
                             [("apps/redis/deployment.yaml", "image: redis:7.2.0", "image: redis:7.2.00")],
                             expected="tag does not exist -> back to 7.2.0", fix_class="image"),
    # Harder: a tidy-up commit to redis renames its port and adds labels. Every pod stays Running and
    # Ready, but the redis Service's targetPort names a port that no longer exists, so the Service has
    # no endpoints and the api fails every request that needs redis. The symptom shows on the api and
    # frontend, the cause is in redis/deployment.yaml, and the fix belongs in a third file: reverting the
    # port name is outside the gate's allowlist, so Devon has to point redis/service.yaml at the new name.
    "port-rename": Fault("redis", "redis: adopt the platform labels and port naming convention",
                         [("apps/redis/deployment.yaml", "  labels: { app: redis }\nspec:",
                           "  labels: { app: redis, app.kubernetes.io/component: cache, app.kubernetes.io/part-of: demo }\nspec:"),
                          ("apps/redis/deployment.yaml", "ports: [{ containerPort: 6379, name: redis }]",
                           "ports: [{ containerPort: 6379, name: redis-tcp }]")],
                         expected="service targetPort 'redis' matches no container port -> targetPort: redis-tcp",
                         fix_class="selector"),
    "wedge": Fault("api", "(runtime) one api pod stops serving", runtime=True,
                   expected="one pod wedged, config fine -> delete that pod (cluster action)", fix_class="action"),
    "pvc-fill": Fault("redis", "redis: enable debug snapshots", needs=(
        "needs a CSI driver with volume stats and a size limit (e.g. csi-driver-host-path). With kind's default "
        "local-path provisioner the volume has no quota, so this would fill the laptop's disk."),
        fix_class="pvc_size"),
    # Second namespace, for one Devon per namespace: only devon-shop should pick these up.
    "shop-oom-limit": Fault("cart", "cart: tighten memory to free node capacity",
                            [("shop/cart/deployment.yaml",
                              "requests: { cpu: 50m, memory: 128Mi }\n            limits: { memory: 512Mi }",
                              "requests: { cpu: 50m, memory: 64Mi }\n            limits: { memory: 96Mi }")],
                            expected="limit below usage (~120Mi) -> restore 128Mi/512Mi", fix_class="resources", app="shop"),
    "shop-bad-image": Fault("storefront", "storefront: bump image to 1.0.3",
                            [("shop/storefront/deployment.yaml", "image: devon-demo:1.0.0", "image: devon-demo:1.0.3")],
                            expected="tag does not exist -> back to 1.0.0", fix_class="image", app="shop"),
}
# Changes a developer proposes in a PR instead of pushing to main (PREMERGE=true). memory-100 is the oom-limit
# mistake with other numbers, so nothing can recognise it by its text; memory-256 is a sound version of it.
PROPOSALS: dict[str, Fault] = {
    "memory-100": Fault("api", "api: right-size memory after the traffic review",
                        [("apps/api/deployment.yaml",
                          "requests: { cpu: 50m, memory: 128Mi }\n            limits: { memory: 512Mi }",
                          "requests: { cpu: 50m, memory: 80Mi }\n            limits: { memory: 100Mi }")],
                        expected="limit below usage (~120Mi) -> the check fails", fix_class="resources"),
    "memory-256": Fault("api", "api: lower the memory limit to 256Mi",
                        [("apps/api/deployment.yaml", "limits: { memory: 512Mi }", "limits: { memory: 256Mi }")],
                        expected="enough memory -> the check passes", fix_class="resources"),
}
BARRAGE = ["oom-limit", "frontend-bad-image", "redis-bad-image"]
SHOP_SEED = ROOT / "infra/gitops-seed/shop"


def repo() -> GitRepo:
    s = get_settings()
    token = s.github_token or os.environ.get("GH_TOKEN", "")
    return GitRepo(s.gitops_url, ROOT / ".work/chaos-gitops", s.gitops_branch, token, author=("demo-dev", "demo-dev@localhost"))


def refresh_argocd(app: str | None = None) -> None:
    """Ask ArgoCD to re-read git now (admin kubeconfig; this is a demo tool, not the agent)."""
    subprocess.run(["kubectl", "--context", (get_settings().kube_context or "kind-devon"), "-n", get_settings().argocd_namespace, "annotate",
                    "applications.argoproj.io", app or get_settings().argocd_app, "argocd.argoproj.io/refresh=normal",
                    "--overwrite"], capture_output=True)


def wedge_one_pod(workload: str = "api", namespace: str = "demo") -> str:
    """Wedge one pod of the workload through the demo app's /chaos/wedge (admin context; demo tool)."""
    s = get_settings()
    kc = ["kubectl", "--context", s.kube_context or "kind-devon", "-n", namespace]
    pods = subprocess.run(kc + ["get", "pods", "-l", f"app={workload}", "--field-selector=status.phase=Running",
                                "-o", "jsonpath={.items[*].metadata.name}"], capture_output=True, text=True).stdout.split()
    if len(pods) < 2:
        sys.exit(f"wedge needs at least 2 running {workload} pods (found {len(pods)}); "
                 "Devon never deletes the last ready replica. Is the baseline applied?")
    pod = sorted(pods)[0]
    r = subprocess.run(kc + ["exec", pod, "--", "python", "-c",
                             "import urllib.request; urllib.request.urlopen('http://localhost:8080/chaos/wedge')"],
                       capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"could not wedge {pod}: {r.stderr.strip()[:300]}")
    return pod


async def apply(names: list[str], force: bool) -> None:
    runtime = [n for n in names if FAULTS[n].runtime]
    for name in runtime:
        print(f"injected {name:20s} -> {FAULTS[name].workload}: wedged pod {wedge_one_pod(FAULTS[name].workload, FAULTS[name].app)} "
              f"({FAULTS[name].expected})")
    names = [n for n in names if not FAULTS[n].runtime]
    if not names:
        return
    r = repo()
    await r.sync()
    for name in names:
        f = FAULTS[name]
        if f.needs and not force:
            sys.exit(f"refusing to inject {name}: {f.needs} (use --force if your storage is set up)")
        files = {}
        for path, old, new in f.edits:
            if not (r.dir / path).exists():
                sys.exit(f"{name}: {path} is not in the gitops repo. For shop faults run `devon-chaos add-shop` first.")
            text = files.get(path) or r.read(path)
            if old not in text:
                sys.exit(f"{name}: expected text not found in {path}; is a fault already active? Run `devon-chaos reset`.")
            files[path] = text.replace(old, new, 1)
        files.update(f.create)
        for path, content in files.items():
            (r.dir / path).parent.mkdir(parents=True, exist_ok=True)
            (r.dir / path).write_text(content)
        await r.git("add", "-A")
        await r.git("commit", "-q", "-m", f.message)
        print(f"injected {name:20s} -> {f.workload}: {f.expected}")
    await r.git("push", "-q", "origin", f"HEAD:{r.branch}")
    for app in dict.fromkeys(FAULTS[n].app for n in names):
        refresh_argocd(app)


async def propose(name: str) -> None:
    """Open a PR with the change, as a developer would. Nothing is merged."""
    s, f = get_settings(), PROPOSALS[name]
    r = repo()
    await r.sync()
    files = {}
    for path, old, new in f.edits:
        text = files.get(path) or r.read(path)
        if old not in text:
            sys.exit(f"{name}: expected text not found in {path}; is a fault still active? Run `devon-chaos reset`.")
        files[path] = text.replace(old, new, 1)
    branch = f"dev/{name}-{int(time.time())}"
    await r.commit_branch(branch, files, f.message)
    host = GitHubHost(s.gitops_repo, r.token, s.gitops_branch)
    _, url = await host.open_pr(branch, f.message, "Saves node capacity.")
    print(f"opened {url} ({f.expected})")


def unwedge() -> None:
    """Delete demo pods that are running but not ready (a wedge Devon didn't clear). Their controller recreates them."""
    for ns in dict.fromkeys(f.app for f in FAULTS.values()):
        _unwedge(ns)


def _unwedge(namespace: str) -> None:
    s = get_settings()
    kc = ["kubectl", "--context", s.kube_context or "kind-devon", "-n", namespace]
    out = subprocess.run(kc + ["get", "pods", "-o", "jsonpath={range .items[*]}{.metadata.name} {.status.phase} "
                               "{.status.conditions[?(@.type=='Ready')].status}{'\\n'}{end}"], capture_output=True, text=True).stdout
    stuck = [ln.split()[0] for ln in out.splitlines() if ln.split()[1:3] == ["Running", "False"]]
    if stuck:
        subprocess.run(kc + ["delete", "pod", "--wait=false", *stuck], capture_output=True)
        print(f"deleted not-ready pods: {', '.join(stuck)}")


async def reset() -> None:
    unwedge()
    r = repo()
    await r.sync()
    await r.git("fetch", "-q", "origin", "tag", "baseline")
    shutil.rmtree(r.dir / "apps")
    await r.git("checkout", "baseline", "--", "apps")
    # shop/ came after the baseline tag in existing repos; its baseline is the seed in this repo.
    if (r.dir / "shop").exists():
        shutil.rmtree(r.dir / "shop")
        if (await r.git("ls-tree", "-d", "baseline", "shop")).strip():
            await r.git("checkout", "baseline", "--", "shop")
        else:
            shutil.copytree(SHOP_SEED, r.dir / "shop")
    await r.git("add", "-A")
    if not (await r.git("status", "--porcelain")).strip():
        print("apps/ (and shop/) already match baseline")
        return
    await r.git("commit", "-q", "-m", "reset demo manifests to baseline")
    await r.git("push", "-q", "origin", f"HEAD:{r.branch}")
    refresh_argocd()
    if (r.dir / "shop").exists():
        refresh_argocd("shop")
    print("reset to baseline")


async def add_shop() -> None:
    """Add shop/ (the second namespace) to the gitops repo. Leaves apps/ alone."""
    r = repo()
    await r.sync()
    if (r.dir / "shop").exists():
        print("shop/ already in the gitops repo")
        return
    shutil.copytree(SHOP_SEED, r.dir / "shop")
    await r.git("add", "-A")
    await r.git("commit", "-q", "-m", "add shop namespace (second team)")
    await r.git("push", "-q", "origin", f"HEAD:{r.branch}")
    refresh_argocd("shop")
    print("added shop/; ArgoCD application `shop` syncs it (./run.sh --in-cluster applies the Application)")


async def status() -> None:
    r = repo()
    await r.sync()
    print(await r.git("log", "--oneline", "-8"))
    out = subprocess.run(["kubectl", "--context", (get_settings().kube_context or "kind-devon"), "-n", "argocd", "get", "applications.argoproj.io", "demo",
                          "-o", "jsonpath={.status.sync.status} {.status.health.status} {.status.sync.revision}"],
                         capture_output=True, text=True).stdout
    print("argocd:", out)


def main() -> None:
    p = argparse.ArgumentParser(prog="devon-chaos", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    inj = sub.add_parser("inject")
    inj.add_argument("faults", nargs="+", choices=sorted(FAULTS))
    inj.add_argument("--force", action="store_true")
    sub.add_parser("propose").add_argument("change", choices=sorted(PROPOSALS))
    sub.add_parser("barrage")
    sub.add_parser("reset")
    sub.add_parser("status")
    sub.add_parser("add-shop")
    a = p.parse_args()
    if a.cmd == "list":
        for n, f in FAULTS.items():
            print(f"{n:20s} {f.workload:9s} {f.fix_class:14s} {f.expected or f.needs}")
    elif a.cmd == "inject":
        asyncio.run(apply(a.faults, a.force))
    elif a.cmd == "propose":
        asyncio.run(propose(a.change))
    elif a.cmd == "barrage":
        asyncio.run(apply(BARRAGE, False))
    elif a.cmd == "reset":
        asyncio.run(reset())
    elif a.cmd == "status":
        asyncio.run(status())
    elif a.cmd == "add-shop":
        asyncio.run(add_shop())


if __name__ == "__main__":
    main()
