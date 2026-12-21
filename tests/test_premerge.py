"""Pre-merge check (agent/premerge.py): what may run, the verdict, incident memory, reporting. No cluster:
kubectl and GitHub are faked; git runs on local repos in tmp_path."""

import subprocess
from types import SimpleNamespace

import pytest
import yaml

from agent import premerge, simulate
from agent.gate.validate import _index
from agent.gitrepo import GitError, GitRepo
from agent.premerge import (BREAKS, SAFE, UNKNOWN, PreMerge, PrJudge, Verdict, change_classes, comment_text, compare,
                            matching_incident, new_image_sources, status_text, tree_problems, unsafe_pods)
from agent.signals import Signal
from agent.simulate import Simulator
from agent.store import Store
from chaos.cli import PROPOSALS
from tests.test_simulate import RENDER, oom_pod

OOM, PROBE = ("OOMKilled", "api OOMKilled"), ("ProbeFailed", "GET api/deps -> 503")
OK = ([], True)


def judged(main, pr, until=90, **kw):
    """Feed the same observation every 5 s; the early verdict, or the final one."""
    j = PrJudge(["api", "redis"], healthy_s=kw.get("healthy_s", 30), start=0)
    for now in range(5, until + 1, 5):
        j.observe({"redis": OK, **main}, {"redis": OK, **pr}, now)
        if v := j.early(now):
            return v, now
    return j.final(until), until


# --- the verdict --------------------------------------------------------------------------

def test_a_crash_only_the_pr_has_is_blamed_on_the_pr_quickly():
    v, now = judged({"api": OK}, {"api": ([OOM], False)})
    assert (v.state, v.workload, v.symptoms) == (BREAKS, "api", ["OOMKilled"]) and now <= 20
    assert v.evidence == ["api OOMKilled"]


def test_a_healthy_pr_is_safe_without_waiting_for_the_whole_window():
    v, now = judged({"api": OK}, {"api": OK})
    assert v.state == SAFE and now < 60


def test_a_failure_main_has_too_is_not_blamed_on_the_pr():
    v, _ = judged({"api": ([OOM], False)}, {"api": ([OOM], False)})
    assert v.state == UNKNOWN and "without the PR either" in v.detail


def test_a_soft_symptom_counts_only_if_it_is_still_there_at_the_end():
    v, now = judged({"api": OK}, {"api": ([PROBE], True)})
    assert v.state == BREAKS and v.symptoms == ["ProbeFailed"] and now == 90
    j = PrJudge(["api"], healthy_s=30, start=0)
    for t in range(5, 45, 5):
        j.observe({"api": OK}, {"api": ([PROBE], True)}, t)   # slow start
        assert j.early(t) is None
    for t in range(45, 80, 5):
        j.observe({"api": OK}, {"api": OK}, t)
    assert j.early(75).state == SAFE


def test_an_unfinished_rollout_is_a_failure_and_a_late_recovery_is_not_proof():
    assert judged({"api": OK}, {"api": ([], False)})[0].symptoms == ["RolloutStuck"]
    j = PrJudge(["api"], healthy_s=30, start=0)
    j.observe({"api": OK}, {"api": ([], False)}, 80)
    j.observe({"api": OK}, {"api": OK}, 90)
    assert j.final(90).state == UNKNOWN


# --- what may run ---------------------------------------------------------------------------

DEP = """apiVersion: apps/v1
kind: Deployment
metadata: {name: api, namespace: demo}
spec:
  replicas: 1
  template:
    spec:
      containers:
        - {name: api, image: "devon-demo:1.0.0", resources: {limits: {memory: 512Mi}}}
"""


def test_new_image_repositories_need_a_person():
    before = _index(DEP)
    assert new_image_sources(before, _index(DEP.replace("1.0.0", "1.0.1"))) == []
    evil = _index(DEP.replace("devon-demo:1.0.0", "evil.example/devon-demo:1.0.0"))
    assert new_image_sources(before, evil) == ["evil.example/devon-demo:1.0.0"]
    job = {("CronJob", "x", ""): {"kind": "CronJob", "spec": {"jobTemplate": {"spec": {"template": {"spec": {
        "initContainers": [{"image": "evil:1"}]}}}}}}}
    assert new_image_sources(before, job) == ["evil:1"]


@pytest.mark.parametrize("spec", [{"hostNetwork": True}, {"volumes": [{"hostPath": {"path": "/"}}]},
                                  {"containers": [{"securityContext": {"privileged": True}}]},
                                  {"containers": [{"securityContext": {"capabilities": {"add": ["SYS_ADMIN"]}}}]}])
def test_pods_with_node_access_are_refused(spec):
    assert unsafe_pods({("Deployment", "api", ""): {"kind": "Deployment", "spec": {"template": {"spec": spec}}}})
    assert unsafe_pods(_index(DEP)) == []


def test_kustomizations_may_not_leave_the_repository(tmp_path):
    (tmp_path / "apps/api").mkdir(parents=True)
    k = tmp_path / "apps/kustomization.yaml"
    k.write_text("resources: [api]\n")
    assert tree_problems(tmp_path, "apps") == []
    for bad in ("https://evil.example/x.yaml", "github.com/evil/repo", "../../etc"):
        k.write_text(yaml.safe_dump({"resources": [bad]}))
        assert tree_problems(tmp_path, "apps"), bad
    k.write_text("helmCharts: [{name: x}]\n")
    assert "helmCharts" in tree_problems(tmp_path, "apps")[0]
    k.write_text("resources: [api]\n")
    (tmp_path / "apps/api/secret.env").symlink_to("/etc/passwd")
    assert "symlink" in tree_problems(tmp_path, "apps")[0]


# --- incident memory ---------------------------------------------------------------------------

def past_incident(store, workload="api", symptom="OOMKilled", fix_class="resources", state="RESOLVED"):
    iid = store.create(f"demo/{workload}", "demo", workload, "critical", "x")
    store.add_signal(iid, Signal("watch", "demo", workload, symptom, "s"))
    store.update(iid, diagnosis={"fix_class": fix_class, "root_cause": "memory limit too low"},
                 fix={"title": "api: restore memory limit"}, pr_url="https://example/pr/3", pr_number=3)
    store.transition(iid, state)
    return iid


def test_change_classes():
    before = _index(DEP)
    assert change_classes(before, _index(DEP.replace("512Mi", "100Mi"))) == {"resources"}
    assert change_classes(before, _index(DEP.replace("1.0.0", "1.0.1").replace("replicas: 1", "replicas: 2"))) == {"image", "replicas"}
    assert change_classes(before, before) == set()


def test_only_a_fixed_incident_with_the_same_failure_and_kind_of_change_matches():
    store = Store(":memory:")
    past_incident(store, state="ESCALATED")
    past_incident(store, symptom="ProbeFailed")
    past_incident(store, workload="redis")
    past_incident(store, fix_class="image")
    assert matching_incident(store, "demo", "api", {"OOMKilled"}, {"resources"}) is None
    iid = past_incident(store)
    assert matching_incident(store, "demo", "api", {"OOMKilled"}, {"resources"})["id"] == iid
    assert matching_incident(store, "shop", "api", {"OOMKilled"}, {"resources"}) is None


def test_report_names_the_incident_and_cluster_text_stays_inert():
    v = Verdict(BREAKS, "api: OOMKilled", "api", ["OOMKilled"], ["api `x`\n@everyone **hi**"], 21)
    inc = {"id": 12, "diagnosis": {"root_cause": "limit"}, "fix": {"title": "restore"}, "pr_url": "https://example/pr/3"}
    text = comment_text("devon/demo", v, "abcdef1234", inc)
    assert "incident #12" in text and "- `api  x @everyone **hi**`" in text
    assert status_text(v, inc) == "Would break api: OOMKilled. Same failure as incident #12"
    assert len(status_text(Verdict(UNKNOWN, "x" * 500), None)) == 140


# --- a sandbox run against a fake cluster ----------------------------------------------------------

class FakeKube:
    def __init__(self, broken=()): self.broken = broken
    def pods(self, ns): return [oom_pod()] if ns.rsplit("-", 1)[1] in self.broken else []
    def deployments(self, ns):
        return [{"metadata": {"name": "api", "generation": 1}, "spec": {"replicas": 1},
                 "status": {"observedGeneration": 1, "updatedReplicas": 1, "availableReplicas": 1}}]
    def endpointslices(self, ns): return []
    def events(self, ns): return []
    def service_get(self, ns, svc, path, timeout=5): return 200, "ok"


@pytest.fixture
def sandbox(monkeypatch):
    applied, deleted, clock = [], [], [1000.0]

    async def fake_kubectl(kubeconfig, *args, stdin=None, timeout=30):
        if args[:2] == ("create", "configmap"):
            return 1, "denied: devon-sim may only write inside devon-sim-* namespaces"
        if args[0] == "apply":
            applied.extend(yaml.safe_load_all(stdin))
        if args[:2] == ("delete", "namespace"):
            deleted.append(args[2])
        return 0, "ok"

    async def tick(_): clock[0] += 5
    monkeypatch.setattr(simulate, "kubectl", fake_kubectl)
    for mod in (simulate, premerge):
        monkeypatch.setattr(mod, "time", SimpleNamespace(time=lambda: clock[0]))
        monkeypatch.setattr(mod, "asyncio", SimpleNamespace(sleep=tick, gather=premerge.asyncio.gather,
                                                            to_thread=premerge.asyncio.to_thread))

    def build(broken=()):
        s = Simulator("kc", ["demo/api:80/deps=api"], window_s=60, healthy_s=20)
        s._kube = FakeKube(broken)
        return s
    return SimpleNamespace(build=build, applied=applied, deleted=deleted)


@pytest.mark.parametrize("broken,state", [(("new",), BREAKS), ((), SAFE), (("main", "new"), UNKNOWN)])
async def test_compare_runs_both_copies_confined_and_cleans_up(sandbox, broken, state):
    v = await compare(sandbox.build(broken), 41, RENDER, RENDER)
    assert v.state == state
    spaces = [d for d in sandbox.applied if d["kind"] == "Namespace"]
    names = {d["metadata"]["name"] for d in spaces}
    assert len(names) == 2 and all(n.startswith("devon-sim-pr41-") for n in names)
    assert all(d["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "baseline"
               and d["metadata"]["labels"]["devon.dev/sim"] == "true" for d in spaces)
    assert all(d["metadata"]["namespace"] in names for d in sandbox.applied if d["kind"] != "Namespace")
    assert set(sandbox.deleted) == names


# --- reading the PR from git -------------------------------------------------------------------------

@pytest.fixture
def git_pr(tmp_path):
    origin, dev = tmp_path / "origin.git", tmp_path / "dev"

    def g(*a, cwd=dev):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True,
                              capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(dev)], check=True, capture_output=True)
    g("checkout", "-q", "-b", "main")
    (dev / "apps").mkdir()
    (dev / "apps/a.yaml").write_text("a: 1\n")
    (dev / "apps/b.yaml").write_text("b: 1\n")
    g("add", "-A"); g("commit", "-qm", "base"); g("push", "-q", "origin", "main")

    def pr(number, **files):
        g("checkout", "-q", "-B", "pr", "HEAD")
        for name, text in files.items():
            (dev / f"apps/{name}.yaml").write_text(text)
        g("add", "-A"); g("commit", "-qm", "change"); g("push", "-q", "-f", "origin", f"HEAD:refs/pull/{number}/head")
        sha = g("rev-parse", "HEAD")
        g("checkout", "-q", "main")
        return sha

    def main(**files):
        for name, text in files.items():
            (dev / f"apps/{name}.yaml").write_text(text)
        g("add", "-A"); g("commit", "-qm", "main moves"); g("push", "-q", "origin", "main")
    return SimpleNamespace(repo=GitRepo(str(origin), tmp_path / "clone"), pr=pr, main=main, tmp=tmp_path)


async def test_the_pr_is_tested_as_it_would_land_on_todays_main(git_pr):
    sha = git_pr.pr(5, a="a: 2\n")
    git_pr.main(b="b: 9\n")
    await git_pr.repo.sync()
    m, p = git_pr.tmp / "m", git_pr.tmp / "p"
    res = await git_pr.repo.export_merge(5, sha, "apps", m, p)
    assert not res["conflict"] and res["main"] != res["pr"]
    assert (m / "apps/a.yaml").read_text() == "a: 1\n" and (m / "apps/b.yaml").read_text() == "b: 9\n"
    assert (p / "apps/a.yaml").read_text() == "a: 2\n" and (p / "apps/b.yaml").read_text() == "b: 9\n"
    assert git_pr.repo.read("apps/a.yaml") == "a: 1\n"   # Devon's own checkout never sees the PR


async def test_conflicts_and_moved_heads_are_reported(git_pr):
    sha = git_pr.pr(6, a="a: 2\n")
    git_pr.main(a="a: 3\n")
    await git_pr.repo.sync()
    assert (await git_pr.repo.export_merge(6, sha, "apps", git_pr.tmp / "m", git_pr.tmp / "p"))["conflict"]
    with pytest.raises(GitError, match="changed while"):
        await git_pr.repo.export_merge(6, "0" * 40, "apps", git_pr.tmp / "m", git_pr.tmp / "p")


# --- the loop ---------------------------------------------------------------------------------------------

class Host:
    def __init__(self, **pr):
        self.pr = {"number": 41, "title": "t", "url": "https://example/pr/41", "draft": False, "author": "dev",
                   "head_sha": "a" * 40, "fork": False, **pr}
        self.statuses, self.comments = [], []
        self.can_set_status = True

    async def list_prs(self): return [self.pr]

    async def comment(self, number, body):
        self.comments.append(body)
        return "https://example/c/1"

    async def set_status(self, sha, state, description, context, url=""):
        if not self.can_set_status:
            raise RuntimeError("403")
        self.statuses.append((state, description))


class Repo:
    main, new = "t1", "t2"

    async def export_merge(self, number, sha, sub, main_dir, pr_dir):
        for d, memory in ((main_dir, "512Mi"), (pr_dir, "100Mi")):
            (d / sub).mkdir(parents=True)
            (d / sub / "kustomization.yaml").write_text("resources: [api.yaml]\n")
            (d / sub / "api.yaml").write_text(DEP.replace("512Mi", memory))
        return {"conflict": False, "main": self.main, "pr": self.new}


@pytest.fixture
def loop(monkeypatch):
    runs = []

    async def fake_compare(sim, number, main, pr):
        runs.append(number)
        return Verdict(BREAKS, "api: OOMKilled", "api", ["OOMKilled"], ["api OOMKilled"], 20)

    async def render(*cmd, **kw):
        from pathlib import Path
        return 0, (Path(cmd[-1]) / "api.yaml").read_text()
    monkeypatch.setattr(premerge, "compare", fake_compare)
    monkeypatch.setattr(premerge, "_run", render)
    said = []

    async def announce(text): said.append(text)

    def build(host=None, repo=None):
        store, host = Store(":memory:"), host or Host()
        s = SimpleNamespace(gitops_apps_path="apps", watch_namespaces=["demo"], name="devon/demo")
        return PreMerge(s, store, repo or Repo(), host, None, SimpleNamespace(announce=announce)), store, host
    return SimpleNamespace(build=build, runs=runs, said=said)


async def test_a_bad_pr_gets_a_red_check_that_names_the_past_incident_once(loop):
    pm, store, host = loop.build()
    iid = past_incident(store)
    await pm.tick()
    await pm.tick()
    assert loop.runs == [41]                      # same commit, same manifests: not run again
    assert [s for s, _ in host.statuses] == ["pending", "failure"]
    assert host.statuses[-1][1] == f"Would break api: OOMKilled. Same failure as incident #{iid}"
    assert len(host.comments) == 1 and f"incident #{iid}" in host.comments[0]
    assert store.premerge_list()[0]["incident_id"] == iid and len(loop.said) == 1


async def test_it_runs_again_when_main_or_the_pr_changes(loop):
    pm, _, host = loop.build()
    await pm.tick()
    pm.repo.main = "t9"
    await pm.tick()
    assert loop.runs == [41, 41] and len(host.comments) == 1   # same verdict: no second comment
    host.pr["head_sha"] = "b" * 40
    await pm.tick()
    assert len(loop.runs) == 3 and len(host.comments) == 2


async def test_a_live_incident_goes_first_and_does_not_wipe_a_verdict(loop):
    pm, store, host = loop.build()
    iid = store.create("demo/api", "demo", "api", "critical", "x")
    await pm.tick()
    await pm.tick()
    assert loop.runs == [] and host.statuses == [("pending", f"Waiting for incident #{iid} to finish")]
    store.transition(iid, "RESOLVED")
    await pm.tick()
    assert host.statuses[-1][0] == "failure"
    store.create("demo/redis", "demo", "redis", "critical", "x")
    await pm.tick()
    assert host.statuses[-1][0] == "failure"


async def test_forks_drafts_and_devons_own_prs_never_run(loop):
    pm, _, host = loop.build(Host(fork=True))
    await pm.tick()
    await pm.tick()
    assert loop.runs == [] and host.statuses[-1][0] == "error" and len(host.comments) == 1
    pm, _, host = loop.build(Host(draft=True))
    await pm.tick()
    pm, store, host2 = loop.build(Host(number=3))
    past_incident(store)                          # Devon's own fix is PR 3
    await pm.tick()
    assert loop.runs == [] and not host.statuses and not host2.statuses


async def test_an_image_from_a_new_source_is_not_run(loop, monkeypatch):
    class Evil(Repo):
        async def export_merge(self, number, sha, sub, main_dir, pr_dir):
            res = await super().export_merge(number, sha, sub, main_dir, pr_dir)
            (pr_dir / sub / "api.yaml").write_text(DEP.replace("devon-demo:", "evil.example/devon-demo:"))
            return res
    pm, store, host = loop.build(repo=Evil())
    await pm.tick()
    assert loop.runs == [] and host.statuses[-1][0] == "error" and "new source" in host.comments[0]


async def test_no_room_in_the_cluster_is_not_the_prs_fault(loop, monkeypatch):
    async def full(*a): return Verdict(BREAKS, "x", "api", ["FailedScheduling"])
    monkeypatch.setattr(premerge, "compare", full)
    pm, store, _ = loop.build()
    monkeypatch.setattr(premerge, "change_classes", lambda *a: {"image"})
    await pm.tick()
    assert store.premerge_list()[0]["state"] == UNKNOWN


async def test_without_status_permission_the_comment_still_goes_out(loop):
    host = Host()
    host.can_set_status = False
    pm, store, _ = loop.build(host)
    await pm.tick()
    assert len(host.comments) == 1 and store.premerge_list()[0]["state"] == BREAKS


def test_demo_proposals_apply_to_the_seed_manifests():
    from agent.config import ROOT
    for p in PROPOSALS.values():
        for path, old, _ in p.edits:
            assert old in (ROOT / "infra/gitops-seed" / path).read_text()


@pytest.mark.parametrize("text", [
    "configMapGenerator: [{name: x, files: ['k=http://127.0.0.1:8088/api/health']}]",
    "configMapGenerator: [{name: x, envs: ['HTTPS://internal.example/x']}]",
    "patches: [{path: 'http://internal.example/p.yaml'}]",
    "Resources: ['http://internal.example/cm.yaml']",      # kustomize ignores the case of a field
    "openapi: {path: schema.json}",
])
def test_a_kustomization_may_not_fetch_anything_from_the_web(tmp_path, text):
    from agent.premerge import tree_problems
    (tmp_path / "apps").mkdir()
    (tmp_path / "apps/kustomization.yaml").write_text(text)
    assert tree_problems(tmp_path, "apps")


def test_ordinary_kustomizations_still_run(tmp_path):
    from agent.premerge import tree_problems
    (tmp_path / "apps").mkdir()
    (tmp_path / "apps/d.yaml").write_text("{}")
    (tmp_path / "apps/kustomization.yaml").write_text(
        "namespace: demo\nresources: [d.yaml]\nconfigMapGenerator: [{name: c, envs: [config.env], literals: ['URL=http://api:80']}]\n")
    assert tree_problems(tmp_path, "apps") == []


def test_a_sandbox_service_can_not_take_over_real_addresses():
    from agent.simulate import rewrite
    docs, _ = rewrite("kind: Service\nmetadata: {name: api}\nspec: {externalIPs: [10.96.0.10], ports: [{port: 80}]}\n", "devon-sim-x")
    assert "externalIPs" not in docs[0]["spec"]
