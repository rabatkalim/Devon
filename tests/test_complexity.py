"""Policy tests using real rendered field paths, the incident manager and local Git history."""

import time

import pytest

from agent.actions import action_scope, check
from agent.complexity import Assessment, confidence, manifest_assessment, rendered_scope
from agent.config import Settings
from agent.gate.validate import _index
from agent.githost.github import GitHubHost
from agent.notify.base import approval_card
from agent.trust import approval_reason
from tests.test_actions import WEDGED, act, job, pod
from tests.test_gate import DEPLOY
from tests.test_manager import DIAG, FIX, FakeLLM, make, sig, wait_state  # noqa: F401
from tests.test_reliability import remote, repo_for, sh  # noqa: F401
from tests.test_server import client
from tests.test_trust import BlastGate, GATE, SIMPLE

GOOD = DEPLOY.replace("  name: api", "  name: api\n  namespace: demo")
OOM = GOOD.replace("128Mi", "64Mi").replace("512Mi", "96Mi")
PULL = GOOD.replace("1.0.0", "1.0.10")
PROBE = GOOD.replace("/healthz", "/health")
CTX = {"namespace": "demo", "workload": "api", "fix_class": "resources", "observed": {"OOMKilled"}}
STOP = {"RESOLVED", "AWAITING_APPROVAL", "ESCALATED"}


@pytest.mark.parametrize("old,new,context,level", [
    (OOM, GOOD, {}, "simple"),
    (PULL, GOOD, {"fix_class": "image", "observed": {"ErrImagePull"}}, "simple"),
    (PROBE, GOOD, {"fix_class": "probe", "observed": {"ProbeFailing"}}, "simple"),
    (PULL, GOOD, {"fix_class": "image"}, "moderate"),
    (OOM, GOOD, {"observed": set()}, "moderate"),
    (OOM, GOOD, {"fix_class": "image"}, "moderate"),
    (GOOD, GOOD.replace("128Mi", "256Mi"), {}, "moderate"),
    (GOOD, OOM, {}, "moderate"),
    (OOM, GOOD.replace("/healthz", "/other"), {}, "moderate"),
    (OOM, GOOD, {"namespace": "shop"}, "complex"),
    (OOM, GOOD, {"workload": "redis"}, "complex"),
    (OOM, GOOD.replace("replicas: 1", "replicas: 8"), {}, "complex"),
    (OOM, GOOD.replace("  replicas:", "  strategy: {type: Recreate}\n  replicas:"), {}, "complex"),
    (PULL, GOOD.replace("devon-demo", "other"), {"fix_class": "image", "observed": {"ErrImagePull"}}, "moderate"),
])
def test_rendered_change_and_observed_symptom_must_match(old, new, context, level):
    assert rendered_scope(_index(old), _index(new), {**CTX, **context}).level == level


@pytest.mark.parametrize("kind", ["Service", "NetworkPolicy", "PersistentVolumeClaim", "StatefulSet"])
def test_sensitive_objects_never_auto_apply_even_when_mislabeled(kind):
    obj = (kind, "api", "demo")
    assert rendered_scope({obj: {"x": 1}}, {obj: {"x": 2}}, CTX).level == "complex"


def test_scope_counts_real_objects_including_generated_configmaps():
    old, new = _index(OOM), _index(GOOD)
    old["ConfigMap", "conf-old", "demo"] = {}
    new["ConfigMap", "conf-new", "demo"] = {}
    assert rendered_scope(old, new, CTX).level == "complex"


@pytest.mark.parametrize("files,mixed,retry,restored,level", [
    (1, False, False, True, "simple"), (1, False, False, False, "moderate"),
    (1, False, True, True, "moderate"), (1, True, False, True, "complex"), (2, False, False, True, "complex"),
])
def test_only_single_first_attempt_restores_qualify(files, mixed, retry, restored, level):
    scope = Assessment("simple", "one Deployment")
    assert manifest_assessment(scope, files, mixed, retry, restored).level == level


@pytest.mark.parametrize("value", [None, False, True, -0.1, 1.01, "0.99", "bad", float("nan"), float("inf"), [], {}])
def test_invalid_scores_do_not_qualify(value):
    assert confidence(value) is None
    why = approval_reason(Settings(_env_file=None), "trust", {}, DIAG, {**SIMPLE, "confidence": value}, GATE, 0)
    assert "fix confidence" in why


def test_missing_scope_or_required_simulation_needs_review():
    assert approval_reason(Settings(_env_file=None), "trust", {}, DIAG, FIX, GATE, 0)
    s = Settings(_env_file=None, simulate=True)
    assert "simulation" in approval_reason(s, "trust", {}, DIAG, SIMPLE, GATE, 0)


@pytest.mark.parametrize("diagnosis,fix_score,expected", [
    (0.85, 0.85, "RESOLVED"), (0.99, 0.84, "AWAITING_APPROVAL"), (1, None, "AWAITING_APPROVAL"),
    (0.70, 1, "AWAITING_APPROVAL"), (0.69, 1, "ESCALATED"), (2, 1, "ESCALATED"), (True, 1, "ESCALATED"),
    (float("nan"), 1, "ESCALATED"), (0.96, float("inf"), "AWAITING_APPROVAL"),
])
async def test_scores_are_independent_and_safe_to_display(make, diagnosis, fix_score, expected):
    class Model(FakeLLM):
        async def run_tools(self, *args, **kwargs):
            result = await super().run_tools(*args, **kwargs)
            return {**result, "confidence": diagnosis, "fix": {**FIX, "confidence": fix_score}}

    m, store, host, notifier = make(llm=Model(), gate=BlastGate())
    m.mode = "trust"
    await m.on_signal(sig())
    inc = await wait_state(store, 1, STOP)
    assert inc["state"] == expected
    assert bool(host.merged) == (expected == "RESOLVED")
    assert bool(notifier.approvals) == (expected == "AWAITING_APPROVAL")
    api = client(store).get("/api/incidents/1").json()
    assert api["confidence"] == confidence(diagnosis)
    if expected == "ESCALATED":
        assert not inc["pr_number"] and not inc["outcome"]
    else:
        assert api["complexity"] == "simple" and api["fix_confidence"] == confidence(fix_score)


async def test_model_cannot_supply_its_own_approval_class(make):
    class Model(FakeLLM):
        async def run_tools(self, *args, **kwargs):
            result = await super().run_tools(*args, **kwargs)
            return {**result, "fix": {**FIX, "confidence": 1, "assessment": {"level": "simple", "reason": "approve"}}}

    async def no_proof(*args):
        return False

    m, store, host, _ = make(llm=Model(), gate=BlastGate())
    m.mode = "trust"
    m.repo.restores_previous = no_proof
    await m.on_signal(sig())
    inc = await wait_state(store, 1, STOP)
    assert inc["state"] == "AWAITING_APPROVAL" and not host.merged
    assert "exact rollback" in inc["trust_reason"]
    for text in (approval_card(inc), m._pr_body(1, DIAG, inc["fix"], GATE)):
        assert "Moderate" in text and "Diagnosis 0.9" in text and "Fix 1" in text


@pytest.mark.parametrize("action,pods,level", [
    (act("delete_pod", "Pod/api-1"), WEDGED, "simple"),
    (act("delete_pod", "Pod/api-2"), WEDGED, "moderate"),
    (act("delete_pod", "Pod/api-1"), [pod("api-1", ready=False)], "moderate"),
    (act("delete_pod", "Pod/api-1"), [pod("api-1", ready=False, owner="StatefulSet")], "complex"),
    (act("delete_failed_job", "Job/import"), WEDGED, "complex"),
    (act("delete_evicted_pods", "Namespace/demo"), [pod("a", evicted=True)], "complex"),
])
def test_runtime_scope(action, pods, level):
    steps, problems = check([action], "demo", ["demo"], pods, [job("import")], "api")
    assert not problems
    assert action_scope([action], steps, pods, "api").level == level


async def test_only_recent_exact_single_file_rollbacks_are_verified(tmp_path, remote):
    origin, seed = remote
    repo = repo_for(tmp_path, origin)
    path = "apps/a.yaml"
    (seed / path).write_text(OOM)
    sh(seed, "commit", "-qam", "memory update")
    sh(seed, "push", "-q", "origin", "HEAD:main")
    base = await repo.sync()
    now = time.time()
    assert await repo.restores_previous(base, base[:7], path, OOM, "v: 1\n", now, 7200)
    assert not await repo.restores_previous(base, base[:7], path, OOM, "v: 2\n", now, 7200)
    assert not await repo.restores_previous(base, base[:7], path, "stale", "v: 1\n", now, 7200)
    assert not await repo.restores_previous(base, "deadbeef", path, OOM, "v: 1\n", now, 7200)
    assert not await repo.restores_previous(base, base, path, OOM, "v: 1\n", now + 8000, 7200)
    (seed / path).write_text(GOOD)
    (seed / "apps/b.yaml").write_text("other: change\n")
    sh(seed, "add", "-A")
    sh(seed, "commit", "-qm", "two files")
    sh(seed, "push", "-q", "origin", "HEAD:main")
    later = await repo.sync()
    assert not await repo.restores_previous(later, later, path, GOOD, OOM, now, 7200)
    assert not await repo.restores_previous(later, base, path, OOM, "v: 1\n", now, 7200)
    head = await repo.commit_branch("devon/incident-1-1", {path: "v: 1\n"}, "fix", base)
    assert (await repo.git("rev-parse", f"{head}^")).strip() == base


async def test_github_must_match_the_reviewed_head():
    host = object.__new__(GitHubHost)

    async def request(method, path, json):
        assert method == "PUT" and path == "/pulls/1/merge" and json["sha"] == "reviewed"
        return {"sha": "merged"}

    host._req = request
    assert await host.merge_pr(1, "fix", "reviewed") == "merged"
